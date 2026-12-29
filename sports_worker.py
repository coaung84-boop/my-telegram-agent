import os
import re
import io
import json
import time
import base64
import asyncio
import hashlib
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import requests
from PIL import Image, ImageDraw, ImageEnhance, ImageFont
from supabase import create_client
from tavily import TavilyClient

from sports_data import (
    MM_TZ,
    MYANMAR_WEEKDAYS,
    SUPABASE_URL,
    SUPABASE_KEY,
    SPORTS_BOT_TOKEN,
    MAIN_BOT_TOKEN,
    ADMIN_USER_ID,
    TAVILY_API_KEY,
    THENEWSAPI_TOKEN,
    GEMINI_KEYS,
    GEMINI_MODELS,
    LIVESCORE_DOMAIN,
    EXTRA_SPORTS_DOMAINS,
    supabase,
    tavily_client,
    _fetch_tipsomatic_deep_stats,
    _fetch_tipsomatic_day_odds,
    _fetch_page_odds_hint,
    _search_bucket_rich,
    _normalize_odds_match_key,
    _cache_prematch_odds,
    _load_cached_prematch_odds,
    _load_tracked_prematch_odds_rows,
    _is_match_started_mmt,
    _collect_sports_bundle,
    FB_PAGE_ID,
    FB_PAGE_ACCESS_TOKEN,
    FOOTBALL_DATA_API_TOKEN,
    _FD_COMPETITION_CODES,
    _token_words,
    _fetch_football_data_matches,
    _fetch_football_data_match_events,
    _is_in_mmt_results_window,
    _collect_finished_fd_events_for_window,
    _match_football_data_event,
    _collect_live_match_snapshot,
    _normalize_live_match_key,
    _BREAKING_RSS_FEEDS,
    _BREAKING_KEYWORDS,
    _LAST_BREAKING_POLL_TS,
    _LAST_THE_NEWS_API_TS,
    _THE_NEWS_API_DAY_KEY,
    _THE_NEWS_API_DAY_COUNT,
    _THE_NEWS_API_MAX_DAILY,
    _fetch_rss_breaking_items,
    _fetch_the_news_api_items,
    _is_breaking_candidate,
    _breaking_dedup_key,
    _already_seen_breaking,
    _mark_seen_breaking,
)
from sports_media import (
    _ROTATION_CURSOR,
    _BAD_SPORTS_KEYS,
    _call_sports_ai,
    _build_live_update_message,
    _build_topic_hook_line,
    _load_graphic_font,
    _find_topic_image_urls,
    _build_branded_graphic_bytes,
    _build_results_card_bytes,
    _prepare_post_photo_bytes,
    _clean_sports_output_text,
    _build_media_package,
)

_SP_URL = (os.getenv("SPORTS_SUPABASE_URL") or "").strip()
_SP_KEY = (
    os.getenv("SPORTS_SUPABASE_SERVICE_ROLE_KEY")
    or os.getenv("SPORTS_SUPABASE_KEY")
    or ""
).strip()
if _SP_URL and _SP_KEY:
    supabase = create_client(_SP_URL, _SP_KEY)
    print(f"[sports_worker] Using SPORTS_SUPABASE_URL: {_SP_URL}", flush=True)
else:
    print("[sports_worker] WARNING: SPORTS_SUPABASE_URL/KEY missing; falling back to default client", flush=True)


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"SPORTS_WORKER_OK")

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()

    def log_message(self, format, *args):
        return


def _start_health_server():
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def _now_mm_dt() -> datetime:
    return datetime.now(MM_TZ)


def _now_mm_str() -> str:
    now_mm = _now_mm_dt()
    return now_mm.strftime(f"%Y-%m-%d ({MYANMAR_WEEKDAYS[now_mm.weekday()]}) %H:%M MMT (+06:30)")


def _normalize_mode(raw_mode: str | None) -> str:
    m = (raw_mode or "preview").strip().lower()
    mapping = {
        "preview": "preview",
        "pre": "preview",
        "post": "post",
        "after": "post",
        "analysis": "post",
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
        "picks": "predictions",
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
    return mapping.get(m, "preview")


def _normalize_single_platform(platforms: list | None) -> str:
    plat_map = {
        "fb": "facebook",
        "facebook": "facebook",
        "tt": "tiktok",
        "tiktok": "tiktok",
        "yt": "youtube",
        "youtube": "youtube",
    }
    if isinstance(platforms, list) and platforms:
        first = str(platforms[0] or "").strip().lower()
        return plat_map.get(first, first or "facebook")
    return "facebook"


def _publish_facebook_feed(message: str) -> tuple[bool, str, str | None]:
    if not FB_PAGE_ID or not FB_PAGE_ACCESS_TOKEN:
        return False, "FB_PAGE_ID or FB_PAGE_ACCESS_TOKEN not configured", None
    try:
        r = requests.post(
            f"https://graph.facebook.com/v21.0/{FB_PAGE_ID}/feed",
            data={"message": message, "access_token": FB_PAGE_ACCESS_TOKEN},
            timeout=20,
        )
        data = r.json() if r.text else {}
        post_id = data.get("id") or data.get("post_id")
        if r.status_code == 200 and post_id:
            return True, f"Published FB post: {post_id}", str(post_id)
        return False, f"FB Graph error HTTP {r.status_code}: {r.text[:200]}", None
    except Exception as e:
        return False, f"FB request exception: {e}", None


def _send_telegram_photo_with_markup(
    bot_token: str,
    chat_id: str | int,
    photo_bytes: bytes,
    caption: str,
    reply_markup: dict | None = None,
):
    if not bot_token or not chat_id:
        return
    clean_cap = (caption or "").strip()
    if photo_bytes:
        short_cap = clean_cap[:950] if len(clean_cap) <= 950 else "🖼️ Post Preview"
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{bot_token}/sendPhoto",
                data={"chat_id": str(chat_id), "caption": short_cap},
                files={"photo": ("post_preview.jpg", io.BytesIO(photo_bytes), "image/jpeg")},
                timeout=20,
            )
            if r.status_code != 200:
                print(f"[sports_worker] Telegram sendPhoto HTTP {r.status_code}: {r.text[:160]}", flush=True)
        except Exception as e:
            print(f"[sports_worker] Telegram sendPhoto warning: {e}", flush=True)

    _send_telegram_with_markup(bot_token, chat_id, clean_cap, reply_markup=reply_markup)


def _send_telegram_with_markup(bot_token: str, chat_id: str | int, text: str, reply_markup: dict | None = None):
    if not bot_token or not chat_id or not text:
        print(f"[sports_worker] Telegram skip: token={bool(bot_token)} chat_id={chat_id!r} text_len={len(text or '')}", flush=True)
        return
    clean = text.strip()
    chunks = [clean[i:i + 3800] for i in range(0, len(clean), 3800)]
    for idx, chunk in enumerate(chunks):
        payload = {"chat_id": str(chat_id), "text": chunk}
        if reply_markup and idx == len(chunks) - 1:
            payload["reply_markup"] = reply_markup
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json=payload,
                timeout=15,
            )
            if r.status_code != 200:
                print(f"[sports_worker] Telegram sendMessage HTTP {r.status_code}: {r.text[:200]}", flush=True)
        except Exception as e:
            print(f"[sports_worker] Telegram send error: {e}", flush=True)


def _publish_or_update_facebook_live(match_key: str, message: str) -> tuple[bool, str]:
    if not FB_PAGE_ID or not FB_PAGE_ACCESS_TOKEN:
        return False, "FB_PAGE_ID or FB_PAGE_ACCESS_TOKEN not configured"

    existing_post_id = None
    if supabase and match_key:
        try:
            res = (
                supabase.table("sports_live_posts")
                .select("fb_post_id")
                .eq("match_key", match_key)
                .limit(1)
                .execute()
            )
            if res.data:
                existing_post_id = res.data[0].get("fb_post_id")
        except Exception as e:
            print(f"[sports_worker] Live post lookup warning: {e}", flush=True)

    try:
        if existing_post_id:
            r = requests.post(
                f"https://graph.facebook.com/v21.0/{existing_post_id}",
                data={"message": message, "access_token": FB_PAGE_ACCESS_TOKEN},
                timeout=20,
            )
            if r.status_code == 200:
                if supabase and match_key:
                    try:
                        supabase.table("sports_live_posts").update({
                            "last_message": message,
                            "updated_at": _now_mm_dt().isoformat(),
                        }).eq("match_key", match_key).execute()
                    except Exception:
                        pass
                return True, f"Updated existing FB post: {existing_post_id}"

        r = requests.post(
            f"https://graph.facebook.com/v21.0/{FB_PAGE_ID}/feed",
            data={"message": message, "access_token": FB_PAGE_ACCESS_TOKEN},
            timeout=20,
        )
        data = r.json() if r.text else {}
        post_id = data.get("id") or data.get("post_id")
        if r.status_code == 200 and post_id:
            if supabase and match_key:
                try:
                    supabase.table("sports_live_posts").upsert({
                        "match_key": match_key,
                        "fb_post_id": post_id,
                        "last_message": message,
                        "updated_at": _now_mm_dt().isoformat(),
                    }, on_conflict="match_key").execute()
                except Exception as e:
                    print(f"[sports_worker] Live post save warning: {e}", flush=True)
            return True, f"Created FB live post: {post_id}"
        return False, f"FB Graph error HTTP {r.status_code}: {r.text[:200]}"
    except Exception as e:
        return False, f"FB request exception: {e}"


def _send_telegram_text(bot_token: str, chat_id: str | int, text: str):
    if not bot_token or not chat_id or not text:
        return
    clean = text.strip()
    for i in range(0, len(clean), 3800):
        chunk = clean[i:i + 3800]
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json={"chat_id": str(chat_id), "text": chunk},
                timeout=15,
            )
            if r.status_code != 200:
                print(f"[sports_worker] Telegram text HTTP {r.status_code}: {r.text[:200]}", flush=True)
        except Exception as e:
            print(f"[sports_worker] Telegram send error: {e}", flush=True)
_FB_HOOKS = {
    "transfers": "ဒီ Transfer က တကယ်လိုအပ်လို့လား၊ အရန်အင်အားသက်သက်လား?",
    "news": "ဒီသတင်းက အသင်းအတွက် တကယ်အရေးပါလား?",
    "preview": "ဒီပွဲမှာ ဘယ်ဘက်က အသာစီးရမယ်ထင်လဲ?",
    "predictions": "ဒီနေ့ပွဲစဉ်တွေထဲ ဘယ်အသင်းတွေ မှန်မယ်ထင်လဲ?",
    "banter": "ဒီပို့စ်အောက်မှာ ဘယ်သူ့ကို အရင် Tag မလဲ?",
    "debate": "ဒီအငြင်းပွားမှုမှာ ဘယ်ဘက်ကို ထောက်ခံမလဲ?",
    "post": "ပွဲအပြီး ဒီဆုံးဖြတ်ချက်အပေါ် ဘယ်လိုမြင်လဲ?",
    "breaking": "ဒီ Breaking News က အသင်းကို ဘယ်လောက်ထိ လှုပ်ခတ်စေမလဲ?",
    "daily": "ဒီနေ့သတင်းတွေထဲ ဘယ်တစ်ခုကို အစိတ်ဝင်စားဆုံးလဲ?",
}

_FB_CTAS = {
    "transfers": "A: ခေါ်သင့်တယ်  |  B: မလိုသေးဘူး — Comment မှာ ရွေးသွားပါ။",
    "news": "A: အပြုသဘောဆောင်တယ်  |  B: စိုးရိမ်စရာရှိတယ် — အမြင်မျှဝေပါ။",
    "preview": "Score ခန့်မှန်းချက်ကို Comment မှာ ချန်ထားခဲ့ပါ။",
    "predictions": "သင့်ရဲ့ Lock Pick ကို Comment မှာ ရေးပါ။",
    "banter": "နောက်ပြောင်စရာ အမြင်လေးတွေ Comment မှာ ထည့်သွားပါ။",
    "debate": "A သို့မဟုတ် B — ဘာကြောင့်လဲဆိုတာ တစ်ကြောင်းတည်း ရေးပါ။",
    "post": "Man of the Match ကို ဘယ်သူပေးမလဲ?",
    "breaking": "နောက်ဆက်တွဲ ဘာဖြစ်လာမယ်ထင်လဲ?",
    "daily": "အကြိုက်ဆုံး အချက်ကို Comment မှာ ပြောပြပါ။",
}


def _apply_fb_engagement_style(mode: str, body_txt: str) -> str:
    if mode == "results_odds":
        return (body_txt or "").strip()

    clean = (body_txt or "").strip()
    hook = _FB_HOOKS.get(mode)
    cta = _FB_CTAS.get(mode, "အမြင်လေးကို Comment မှာ ရေးသွားပါ။")

    first_line = clean.splitlines()[0].strip() if clean else ""
    if hook and hook not in clean and not first_line.endswith(("?", "လဲ။", "လား။")):
        clean = f"{hook}\n\n{clean}".strip()
    if cta and cta not in clean and "Comment" not in clean[-120:]:
        clean = f"{clean}\n\n{cta}".strip()
    return clean

def _process_one_job(job: dict):
    job_id = job.get("id")
    topic = (job.get("topic") or "").strip() or "football match preview"
    mode = _normalize_mode(job.get("job_type") or job.get("mode") or "preview")
    single_platform = _normalize_single_platform(job.get("platforms") or ["facebook"])
    req_by = job.get("requested_by") or ADMIN_USER_ID
    now_iso = _now_mm_dt().isoformat()

    print(f"[sports_worker] Processing job #{job_id}: {topic!r} (mode={mode}, platform={single_platform})", flush=True)
    supabase.table("sports_media_jobs").update({
        "status": "processing",
        "updated_at": now_iso,
    }).eq("id", job_id).execute()

    try:
        bundle = _collect_sports_bundle(topic, mode=mode)
        pkg = _build_media_package(topic, [single_platform], bundle, mode=mode)

        body_txt = (pkg.get("content") or "").strip()
        dup_patterns = [
            r"^မင်္ဂလာပါရှင်\s*\n+",
            r"^The broadcaster မှ သင်ဇာဖြစ်ပါတယ်။\s*\n+",
            r"^[^\n]*(?:ပွဲစဉ်များရဲ့ လက်ရှိအခြေအနေနဲ့ ဈေးနှိုင်းယှဉ် ခန့်မှန်းချက်များကို တင်ဆက်လိုက်ပါတယ်ရှင်။|ပွဲကြိုသုံးသပ်ချက်များကို တင်ဆက်လိုက်ရပါတယ်ရှင်။|ပွဲပြီးသုံးသပ်ချက်များကို တင်ဆက်ပေးလိုက်ပါတယ်ရှင်။)\s*\n+",
            r"^ဒီနေ့[^\n]*သုံးသပ်ခန့်မှန်းချက်\s*\n+",
        ]
        for pat in dup_patterns:
            body_txt = re.sub(pat, "", body_txt, count=1).strip()

        body_txt = re.sub(r"သင်ဇာ့ရဲ့\s*page\s*ကို", "ဒီ page ကို", body_txt)
        body_txt = re.sub(r"သင်ဇာ့?", "", body_txt)
        body_txt = re.sub(r"[ \t]{2,}", " ", body_txt)
        body_txt = re.sub(r"\n{3,}", "\n\n", body_txt).strip()
        body_txt = _apply_fb_engagement_style(mode, body_txt)
        skip_br = {
            "the", "and", "for", "in", "on", "of", "to", "with", "a", "an",
            "breaking", "news", "official", "live", "update", "football", "soccer",
            "league", "cup", "match", "report", "watch", "how", "why", "what",
        }
        br_tags: list[str] = []
        for m_cap in re.findall(r"\b[A-Z][a-zA-Z]{2,}(?:\s+[A-Z][a-zA-Z]{2,})?\b", topic or ""):
            words_cap = [w for w in m_cap.split() if w.lower() not in skip_br]
            if words_cap:
                t_val = "#" + "".join(w.capitalize() for w in words_cap[:2])
                if t_val not in br_tags and len(t_val) > 1:
                    br_tags.append(t_val)
            if len(br_tags) >= 2:
                break
        br_tag_str = (" " + " ".join(br_tags)) if br_tags else ""
        if "#Thebroadcaster" not in body_txt:
            body_txt = f"{body_txt}\n\n#Thebroadcaster #နောက်ဆုံးရသတင်း #ဘောလုံးသတင်း #အားကစား{br_tag_str}".strip()

        notify_token = (os.getenv("MAIN_BOT_TOKEN") or MAIN_BOT_TOKEN or SPORTS_BOT_TOKEN or "").strip()
        target_chat = req_by or (os.getenv("ADMIN_USER_ID") or ADMIN_USER_ID)
        print(f"[sports_worker] notify job #{job_id}: chat={target_chat}, has_token={bool(notify_token)}", flush=True)

        detailed_modes = {"preview", "debate", "post"}
        if mode in detailed_modes:
            full_msg = f"မင်္ဂလာပါရှင်\nThe broadcaster မှ သင်ဇာဖြစ်ပါတယ်။\n\n{body_txt}".strip()
        elif mode == "results_odds":
            m_chart = re.search(r"📊[^\n]*\n[\s\S]*", body_txt)
            clean_res = m_chart.group(0).strip() if m_chart else body_txt
            clean_res = re.sub(r"\n*(?:🔍\s*)?သုံးသပ်ချက်[\s\S]*$", "", clean_res).strip()
            clean_res = "\n".join(
                ln for ln in clean_res.splitlines()
                if not re.match(r"^\s*-\s*(?:⚽|🟥)\b", ln)
            ).strip()
            clean_res = re.sub(r"\n*နောက်ထပ် ရလဒ်အချက်အလက်များ[^\n]*", "", clean_res).strip()
            clean_res = re.sub(r"\n*သဘောကျတယ်ဆို ဒီ page ကို Like and Follow[^\n]*", "", clean_res).strip()
            clean_res = re.sub(r"(?:\n*#[A-Za-z0-9_\u1000-\u109F]+(?:\s+#[A-Za-z0-9_\u1000-\u109F]+)*)+\s*$", "", clean_res).strip()
            fixed_lines = []
            for ln in clean_res.splitlines():
                s_ln = ln.strip()
                m_ball_odds = re.match(r"^-\s*⚽\s*(\d+\.\d{2}\s*/\s*\d+\.\d{2}\s*/\s*\d+\.\d{2})$", s_ln)
                if m_ball_odds:
                    fixed_lines.append(f"- ပေါက်ဈေး: {m_ball_odds.group(1)}")
                    continue
                if re.match(r"^-\s*⚽\s*(?:ပေါက်ဈေး|မတွေ့ရှိပါ|\d+\.\d{2})", s_ln) and not re.search(r"[A-Za-z]{2,}", re.sub(r"ပေါက်ဈေး|မတွေ့ရှိပါ", "", s_ln)):
                    continue
                fixed_lines.append(ln)
            clean_res = "\n".join(fixed_lines).strip()
            one_line_end = "ယမန်နေ့ ရလဒ်တွေထဲမှာ ဘယ်ပွဲက အံ့အားအသင့်ဆုံး ဖြစ်ခဲ့လဲ။"
            full_msg = f"{clean_res}\n\n{one_line_end}\n\n#Thebroadcaster #ပွဲပြီးရလဒ် #ဘောလုံး".strip()
        else:
            full_msg = body_txt.strip()

        if mode == "live" and single_platform == "facebook":
            m_key = _normalize_live_match_key(topic)
            _, fd_bundle_str, fd_fin = _match_football_data_event(topic) if FOOTBALL_DATA_API_TOKEN else (None, "", False)
            fd_sig = ""
            fd_summary = ""
            if fd_bundle_str and " :: " in fd_bundle_str:
                fd_sig, fd_summary = fd_bundle_str.split(" :: ", 1)

            tavily_snap = _collect_live_match_snapshot(topic) if tavily_client else ""
            combined_snap = "\n\n".join([x for x in (fd_summary, tavily_snap) if x]).strip()

            live_msg = f"မင်္ဂလာပါရှင်\nThe broadcaster မှ သင်ဇာဖြစ်ပါတယ်။\n\n{topic} ပွဲ စတင်နေပါပြီရှင်\n\n⚽ Kickoff live"
            live_sig = fd_sig
            is_fin = fd_fin
            if combined_snap:
                try:
                    gen_msg, gen_sig, gen_fin = _build_live_update_message(topic, combined_snap, prev_msg="")
                    if gen_msg:
                        live_msg = gen_msg
                    if not live_sig:
                        live_sig = gen_sig
                    has_active_fd = bool(fd_sig and not fd_fin)
                    is_fin = bool(fd_fin or (not has_active_fd and gen_fin and not re.search(r"\b\d{1,3}'\b", combined_snap)))
                except Exception as e_live:
                    print(f"[sports_worker] Live snapshot format fallback: {e_live}", flush=True)

            ok_fb, fb_info = _publish_or_update_facebook_live(m_key, live_msg)
            if ok_fb and supabase and m_key:
                try:
                    supabase.table("sports_live_posts").update({
                        "topic": topic,
                        "is_tracking": (not is_fin),
                        "last_signature": live_sig or re.sub(r"\s+", " ", live_msg[:180]).strip(),
                        "last_checked_at": _now_mm_dt().isoformat(),
                    }).eq("match_key", m_key).execute()
                except Exception:
                    pass

            track_note = " (Auto-tracking ON)" if (ok_fb and not is_fin) else (" (Match FT - tracking stopped)" if is_fin else "")
            fb_status_note = f"\n\n📣 FB Live Status: {fb_info}{track_note}" if ok_fb else f"\n\n⚠️ FB Live Note: {fb_info}"
            supabase.table("sports_media_jobs").update({
                "status": "done",
                "updated_at": _now_mm_dt().isoformat(),
                "source_bundle": bundle,
                "draft_message": live_msg,
                "output_debate": pkg["debate"],
                "output_facebook": live_msg,
                "output_tiktok": pkg["tiktok"],
                "output_youtube": pkg["youtube"],
                "media_prompts": pkg["media_prompts"],
                "delivered": True,
            }).eq("id", job_id).execute()
            if notify_token and target_chat:
                _send_telegram_text(notify_token, target_chat, f"{live_msg}{fb_status_note}".strip())
        elif mode == "results_odds" and single_platform == "facebook":
            cur_key = (
                (bundle.get("today_mm") if isinstance(bundle, dict) else "")
                or _now_mm_dt().strftime("%Y-%m-%d")
            )
            yest_key = (
                (bundle.get("yesterday_mm") if isinstance(bundle, dict) else "")
                or (_now_mm_dt() - timedelta(days=1)).strftime("%Y-%m-%d")
            )
            extra_blob = str((bundle.get("extra") if isinstance(bundle, dict) else "") or "")
            has_verified_fd_match = (
                "[Verified-Finished-Matches-In-MMT-Window" in extra_blob
                and "None found." not in extra_blob.split("[Supplementary-Goalscorer-Search-Reports-In-Window]")[0]
            )
            has_tipsomatic_score_line = bool(
                re.search(r"(?m)^[•\-]\s*\S.+?\s+\d{1,2}\s*[-–:]\s*\d{1,2}\s+\S+", extra_blob or "")
            )
            has_formatted_match_line = bool(
                re.search(r"(?:^|\n)[•\-]\s*[A-Za-z][^\n]{1,60}\s+\d{1,2}\s*[-–]\s*\d{1,2}\s+[A-Za-z][^\n]{1,60}", full_msg)
                or re.search(r"(?:^|\n)[•\-]\s*[A-Za-z][^\n]{1,50}\s+\d{1,2}\s*[-–]\s*\d{1,2}\s+[A-Za-z][^\n]{1,50}", extra_blob)
            )
            no_match_phrasing = any(
                w in full_msg
                for w in (
                    "အချက်အလက် မရှိသေးပါ",
                    "ရလဒ် အချက်အလက် မရှိ",
                    "မတွေ့ရှိပါ",
                    "ဆက်လက်တင်ဆက်ပေးသွားမည်",
                )
            )
            has_verified_ts_result = bool(
                re.search(r"\[Tipsomatic-\d{4}-\d{2}-\d{2}[^\]]*\]:\s*\n•\s*\S.+?\s+\d{1,2}\s*[-–]\s*\d{1,2}\s+\S+", extra_blob or "")
            )
            has_fallback_feed_result = bool(
                re.search(r"(?m)^•\s*\S.+?\s+\d{1,2}\s*[-–]\s*\d{1,2}\s+\S+.*\[(?:RSS|NewsData|BBC Sport|Sky Sports|The Guardian)\]", extra_blob or "")
            )
            has_real_res = bool(
                (has_verified_fd_match or has_verified_ts_result or has_fallback_feed_result)
                and not no_match_phrasing
            )
            force_post = os.getenv("FORCE_RESULTS_ODDS_POST", "").strip().lower() in ("1", "true", "yes")

            if not has_real_res and not force_post:
                skip_note = f"⏭️ Skipped daily results_odds ({yest_key} -> {cur_key}): ယမန်နေ့ ({yest_key}) သတ်မှတ်အချိန်အတွင်း ပြီးဆုံးသည့် ပွဲရလဒ် မရှိသဖြင့် FB ပေါ် မတင်ပါ။"
                diag_reason = (
                    f"No finished match results in MMT window "
                    f"(fd={has_verified_fd_match}, ts={has_tipsomatic_score_line}, "
                    f"fmt={has_formatted_match_line}, no_phr={no_match_phrasing}, "
                    f"tracked_odds={len(_load_tracked_prematch_odds_rows([yest_key, cur_key]))})"
                )
                supabase.table("sports_media_jobs").update({
                    "status": "skipped",
                    "updated_at": _now_mm_dt().isoformat(),
                    "source_bundle": bundle,
                    "draft_message": full_msg,
                    "output_facebook": full_msg,
                    "error_log": diag_reason[:300],
                    "delivered": False,
                }).eq("id", job_id).execute()
                if notify_token and target_chat:
                    _send_telegram_text(notify_token, target_chat, skip_note)
                print(f"[sports_worker] {skip_note}", flush=True)
                return

            card_bytes = _build_results_card_bytes(
                topic=topic,
                results_text=full_msg,
                date_label=f"{yest_key} 18:00 - {cur_key} 07:00 MMT",
            )
            ok_fb, fb_info, fb_post_id = False, "", None
            if card_bytes and FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN:
                try:
                    rp = requests.post(
                        f"https://graph.facebook.com/v21.0/{FB_PAGE_ID}/photos",
                        data={"caption": full_msg, "access_token": FB_PAGE_ACCESS_TOKEN},
                        files={"source": ("results_card.jpg", io.BytesIO(card_bytes), "image/jpeg")},
                        timeout=25,
                    )
                    pdata = rp.json() if rp.text else {}
                    pid = pdata.get("post_id") or pdata.get("id")
                    if rp.status_code == 200 and pid:
                        ok_fb, fb_info, fb_post_id = True, f"Published FB photo post: {pid}", str(pid)
                except Exception as e_photo:
                    print(f"[sports_worker] FB results photo fallback: {e_photo}", flush=True)
            if not ok_fb:
                ok_fb, fb_info, fb_post_id = _publish_facebook_feed(full_msg)
            now_done = _now_mm_dt().isoformat()
            if ok_fb:
                supabase.table("sports_media_jobs").update({
                    "status": "published",
                    "fb_post_id": fb_post_id,
                    "updated_at": now_done,
                    "source_bundle": bundle,
                    "draft_message": full_msg,
                    "output_facebook": full_msg,
                    "media_prompts": pkg["media_prompts"],
                    "delivered": True,
                }).eq("id", job_id).execute()
                if notify_token and target_chat:
                    _send_telegram_text(notify_token, target_chat, f"✅ Auto-Published FB Post (Job #{job_id})\n{fb_info}\n\n{full_msg}")
            else:
                supabase.table("sports_media_jobs").update({
                    "status": "failed",
                    "error_log": fb_info[:300],
                    "updated_at": now_done,
                    "source_bundle": bundle,
                    "draft_message": full_msg,
                    "output_facebook": full_msg,
                    "media_prompts": pkg["media_prompts"],
                    "delivered": False,
                }).eq("id", job_id).execute()
                if notify_token and target_chat:
                    _send_telegram_text(notify_token, target_chat, f"❌ Auto-Publish FB Failed (Job #{job_id}): {fb_info}")
        elif single_platform == "facebook":
            ctx_blob = (body_txt or "")[:2000]
            if isinstance(bundle, dict):
                ls_txt = str(bundle.get("livescore") or "")
                t_tokens = [
                    t.lower()
                    for t in re.findall(r"[A-Za-z0-9]{3,}", topic or "")
                    if t.lower() not in ("today", "tomorrow", "predictions", "prediction", "preview", "post", "fb", "facebook")
                ]
                matched_lines = [
                    ln.strip()
                    for ln in ls_txt.splitlines()
                    if ln.strip() and any(tok in ln.lower() for tok in t_tokens)
                ]
                if matched_lines:
                    ctx_blob = f"{ctx_blob}\n" + "\n".join(matched_lines[:20])
                ctx_blob = ctx_blob[:3000]
            if mode == "predictions":
                hook_seed = _build_topic_hook_line(topic, mode, context_blob=ctx_blob)
            else:
                hook_seed = next(
                    (
                        ln.strip()
                        for ln in body_txt.splitlines()
                        if ln.strip()
                        and not ln.strip().startswith("#")
                        and not ln.strip().startswith("http")
                    ),
                    topic,
                )
            full_msg = re.sub(r"\bMMT\s*-\s*(\d{4}-\d{2}-\d{2})\|\s*", r"MMT - \1 ", full_msg)
            full_msg = re.sub(r"\s*\((?:UTC|GMT|UK)[^)]*\)", "", full_msg, flags=re.I)
            full_msg = re.sub(r"\s+အတွက်\s+ရဲ့\s+", " အတွက် ", full_msg)
            full_msg = re.sub(r"(?m)^(\s*[•\-]?\s*)ရဲ့ခန့်မှန်းရလဒ်:", r"\1ခန့်မှန်းရလဒ်:", full_msg)
            if mode == "predictions":
                full_msg = re.sub(r"^[^\n]*(?:Super Cup|မှားစရာရှိလဲ)[^\n]*\n+", "", full_msg, flags=re.I).strip()
            photo_hook = topic if mode == "predictions" else hook_seed
            photo_bytes = _prepare_post_photo_bytes(topic, mode, hook_line=photo_hook) if mode != "live" else b""
            photo_b64 = base64.b64encode(photo_bytes).decode("ascii") if photo_bytes else None
            update_payload = {
                "status": "pending_approval",
                "updated_at": _now_mm_dt().isoformat(),
                "source_bundle": bundle,
                "draft_message": full_msg,
                "output_debate": pkg["debate"],
                "output_facebook": pkg["facebook"],
                "output_tiktok": pkg["tiktok"],
                "output_youtube": pkg["youtube"],
                "media_prompts": pkg["media_prompts"],
                "delivered": False,
            }
            if photo_b64:
                update_payload["draft_photo_base64"] = photo_b64
            try:
                supabase.table("sports_media_jobs").update(update_payload).eq("id", job_id).execute()
            except Exception as e_col:
                if "draft_photo_base64" in str(e_col):
                    update_payload.pop("draft_photo_base64", None)
                    supabase.table("sports_media_jobs").update(update_payload).eq("id", job_id).execute()
                else:
                    raise
            approval_markup = {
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
            if notify_token and target_chat:
                if mode != "live" and photo_bytes:
                    _send_telegram_photo_with_markup(
                        notify_token,
                        target_chat,
                        photo_bytes,
                        full_msg,
                        reply_markup=approval_markup,
                    )
                else:
                    _send_telegram_with_markup(
                        notify_token,
                        target_chat,
                        full_msg,
                        reply_markup=approval_markup,
                    )
        else:
            supabase.table("sports_media_jobs").update({
                "status": "done",
                "updated_at": _now_mm_dt().isoformat(),
                "source_bundle": bundle,
                "draft_message": full_msg,
                "output_debate": pkg["debate"],
                "output_facebook": pkg["facebook"],
                "output_tiktok": pkg["tiktok"],
                "output_youtube": pkg["youtube"],
                "media_prompts": pkg["media_prompts"],
                "delivered": True,
            }).eq("id", job_id).execute()
            if notify_token and target_chat:
                _send_telegram_text(notify_token, target_chat, full_msg)

        print(f"[sports_worker] Done job #{job_id}", flush=True)
    except Exception as e:
        err_txt = f"{type(e).__name__}: {str(e)[:300]}"
        print(f"[sports_worker] Failed job #{job_id}: {err_txt}", flush=True)
        supabase.table("sports_media_jobs").update({
            "status": "failed",
            "updated_at": _now_mm_dt().isoformat(),
            "error_log": err_txt,
        }).eq("id", job_id).execute()

        notify_token = (os.getenv("SPORTS_BOT_TOKEN") or SPORTS_BOT_TOKEN or os.getenv("MAIN_BOT_TOKEN") or MAIN_BOT_TOKEN or "").strip()
        if notify_token and req_by:
            _send_telegram_text(
                notify_token,
                req_by,
                f"❌ Sports Media Job #{job_id} မအောင်မြင်ပါ ({topic})\nအကြောင်းရင်း: {err_txt}",
            )


def _process_due_scheduled_jobs():
    if not supabase:
        return
    now_mm = _now_mm_dt()
    try:
        res = (
            supabase.table("sports_media_jobs")
            .select("*")
            .eq("status", "scheduled")
            .order("scheduled_at", desc=False)
            .limit(5)
            .execute()
        )
        for job in (res.data or []):
            sched_raw = job.get("scheduled_at")
            if not sched_raw:
                continue
            try:
                sched_dt = datetime.fromisoformat(str(sched_raw).replace("Z", "+00:00"))
                sched_mm = sched_dt.replace(tzinfo=MM_TZ) if sched_dt.tzinfo is None else sched_dt.astimezone(MM_TZ)
            except Exception:
                continue
            if sched_mm <= now_mm:
                job_id = job.get("id")
                msg_txt = (job.get("draft_message") or job.get("output_facebook") or "").strip()
                req_by = job.get("requested_by") or ADMIN_USER_ID
                ok_fb, fb_info, fb_post_id = _publish_facebook_feed(msg_txt)
                if ok_fb:
                    supabase.table("sports_media_jobs").update({
                        "status": "published",
                        "fb_post_id": fb_post_id,
                        "delivered": True,
                        "updated_at": now_mm.isoformat(),
                    }).eq("id", job_id).execute()
                    notify_token = (os.getenv("MAIN_BOT_TOKEN") or MAIN_BOT_TOKEN or SPORTS_BOT_TOKEN or "").strip()
                    if notify_token and req_by:
                        _send_telegram_text(notify_token, req_by, f"✅ Scheduled FB Post Published (Job #{job_id})\n{fb_info}")
                else:
                    supabase.table("sports_media_jobs").update({
                        "status": "failed",
                        "error_log": fb_info[:300],
                        "updated_at": now_mm.isoformat(),
                    }).eq("id", job_id).execute()
                    notify_token = (os.getenv("SPORTS_BOT_TOKEN") or SPORTS_BOT_TOKEN or MAIN_BOT_TOKEN or "").strip()
                    if notify_token and req_by:
                        _send_telegram_text(notify_token, req_by, f"❌ Scheduled FB Post Failed (Job #{job_id}): {fb_info}")
    except Exception as e:
        print(f"[sports_worker] Scheduled check error: {e}", flush=True)


def _is_mmt_quiet_hours(now_mm: datetime) -> bool:
    start_h = int(os.getenv("QUIET_HOURS_START_MMT", "22"))
    end_h = int(os.getenv("QUIET_HOURS_END_MMT", "6"))
    if start_h == end_h:
        return False
    if start_h > end_h:
        return now_mm.hour >= start_h or now_mm.hour < end_h
    return start_h <= now_mm.hour < end_h


def _poll_breaking_news():
    global _LAST_BREAKING_POLL_TS
    if not supabase or not ADMIN_USER_ID:
        return
    now_mm = _now_mm_dt()
    quiet_skip = os.getenv("BREAKING_QUIET_SKIP", "1").strip().lower() in ("1", "true", "yes")
    if quiet_skip and _is_mmt_quiet_hours(now_mm):
        return
    poll_sec = float(os.getenv("BREAKING_POLL_INTERVAL_SEC", "600"))
    now_mono = time.monotonic()
    if _LAST_BREAKING_POLL_TS and (now_mono - _LAST_BREAKING_POLL_TS) < poll_sec:
        return
    _LAST_BREAKING_POLL_TS = now_mono

    rss_items = _fetch_rss_breaking_items(limit_per_feed=12)
    candidates = [it for it in rss_items if _is_breaking_candidate(it)]

    new_candidates: list[dict] = []
    for it in candidates:
        dk = _breaking_dedup_key(it)
        if not _already_seen_breaking(dk):
            it["_dedup_key"] = dk
            new_candidates.append(it)

    if THENEWSAPI_TOKEN:
        api_items = _fetch_the_news_api_items()
        for it in api_items:
            if _is_breaking_candidate(it):
                dk = _breaking_dedup_key(it)
                if not _already_seen_breaking(dk):
                    it["_dedup_key"] = dk
                    new_candidates.append(it)

    if not new_candidates:
        return

    for top_item in new_candidates[:3]:
        dk = top_item["_dedup_key"]
        title = top_item.get("title", "")
        src_lbl = top_item.get("source", "Feed")
        summary_txt = top_item.get("summary", "")
        url_txt = top_item.get("link", "")

        tavily_extra = ""
        use_breaking_tavily = os.getenv("BREAKING_USE_TAVILY_VERIFY", "0").strip().lower() in ("1", "true", "yes")
        if use_breaking_tavily and tavily_client:
            try:
                today_mm_str = _now_mm_dt().strftime("%Y-%m-%d")
                tavily_extra = _search_bucket_rich(
                    f"{title} football breaking transfer injury news {today_mm_str}",
                    EXTRA_SPORTS_DOMAINS,
                    time_range="day",
                    max_results=2,
                    label="Breaking-Verify",
                    snippet_len=400,
                    search_depth="basic",
                    topic_type="news",
                )
            except Exception:
                pass

        now_mm_brk = _now_mm_dt()
        bundle = {
            "date": now_mm_brk.strftime("%Y-%m-%d"),
            "today_mm": now_mm_brk.strftime("%Y-%m-%d"),
            "yesterday_mm": (now_mm_brk - timedelta(days=1)).strftime("%Y-%m-%d"),
            "tomorrow_mm": (now_mm_brk + timedelta(days=1)).strftime("%Y-%m-%d"),
            "mode": "breaking",
            "livescore": f"[{src_lbl}] {title}\n{summary_txt}\nURL: {url_txt}".strip(),
            "extra": tavily_extra or "အပို sports source data မတွေ့ပါ။",
        }

        try:
            pkg = _build_media_package(title, ["facebook"], bundle, mode="breaking")
            body_txt = (pkg.get("content") or "").strip()
            body_txt = re.sub(r"သင်ဇာ့ရဲ့\s*page\s*ကို", "ဒီ page ကို", body_txt)
            body_txt = re.sub(r"သင်ဇာ့?", "", body_txt)
            body_txt = re.sub(r"[ \t]{2,}", " ", body_txt)
            body_txt = re.sub(r"\n{3,}", "\n\n", body_txt).strip()
            body_txt = _apply_fb_engagement_style("breaking", body_txt)
            if "#Thebroadcaster" not in body_txt:
                body_txt = f"{body_txt}\n\n#Thebroadcaster #နောက်ဆုံးရသတင်း #ဘောလုံးသတင်း #အားကစား".strip()
            full_msg = body_txt.strip()

            now_iso = _now_mm_dt().isoformat()
            ins = supabase.table("sports_media_jobs").insert({
                "requested_by": int(ADMIN_USER_ID),
                "topic": title[:250],
                "platforms": ["facebook"],
                "job_type": "breaking",
                "status": "pending_approval",
                "source_bundle": bundle,
                "draft_message": full_msg,
                "output_facebook": full_msg,
                "media_prompts": pkg.get("media_prompts") or [],
                "delivered": False,
                "updated_at": now_iso,
            }).execute()
            job_id = (ins.data or [{}])[0].get("id")
            _mark_seen_breaking(top_item, dk, job_id=job_id)

            notify_token = (os.getenv("MAIN_BOT_TOKEN") or MAIN_BOT_TOKEN or SPORTS_BOT_TOKEN or "").strip()
            if notify_token:
                approval_markup = {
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
                _send_telegram_with_markup(
                    notify_token,
                    ADMIN_USER_ID,
                    f"🚨 Breaking News Draft #{job_id} ({src_lbl})\n\n{full_msg}",
                    reply_markup=approval_markup,
                )
        except Exception as e:
            print(f"[sports_worker] Breaking news job error: {e}", flush=True)


_LAST_LIVE_POLL_TS = 0.0


def _update_fb_post_text(post_id: str, message: str) -> bool:
    if not (post_id and message and FB_PAGE_ACCESS_TOKEN):
        return False
    try:
        r = requests.post(
            f"https://graph.facebook.com/v21.0/{post_id}",
            data={"message": message, "access_token": FB_PAGE_ACCESS_TOKEN},
            timeout=15,
        )
        return r.status_code == 200
    except Exception as e:
        print(f"[sports_worker] FB edit warning ({post_id}): {e}", flush=True)
        return False


def _poll_tracked_live_matches():
    global _LAST_LIVE_POLL_TS
    if not supabase or not FB_PAGE_ID or not FB_PAGE_ACCESS_TOKEN:
        return
    if not FOOTBALL_DATA_API_TOKEN and not tavily_client:
        return
    now_mm_q = _now_mm_dt()
    base_live_sec = float(os.getenv("LIVE_POLL_INTERVAL_SEC", "90"))
    quiet_live_sec = float(os.getenv("LIVE_QUIET_POLL_INTERVAL_SEC", "900"))
    live_interval = quiet_live_sec if _is_mmt_quiet_hours(now_mm_q) else base_live_sec
    now_mono = time.monotonic()
    if now_mono - _LAST_LIVE_POLL_TS < live_interval:
        return
    _LAST_LIVE_POLL_TS = now_mono

    try:
        res = (
            supabase.table("sports_live_posts")
            .select("*")
            .eq("is_tracking", True)
            .order("updated_at", desc=False)
            .limit(3)
            .execute()
        )
        tracked_rows = res.data or []
    except Exception as e:
        print(f"[sports_worker] Tracked live lookup error: {e}", flush=True)
        return

    now_mm = _now_mm_dt()
    for item in tracked_rows:
        m_key = (item.get("match_key") or "").strip()
        fb_post_id = (item.get("fb_post_id") or "").strip()
        topic_lbl = (item.get("topic") or m_key).strip()
        prev_msg = (item.get("last_message") or "").strip()
        prev_sig = (item.get("last_signature") or "").strip()
        if not m_key or not fb_post_id or not topic_lbl:
            continue

        try:
            fd_sig = ""
            fd_summary = ""
            fd_fin = False
            if FOOTBALL_DATA_API_TOKEN:
                _, fd_raw, fd_fin = _match_football_data_event(topic_lbl)
                if fd_raw and " :: " in fd_raw:
                    fd_sig, fd_summary = fd_raw.split(" :: ", 1)

            if fd_sig and prev_sig and fd_sig == prev_sig:
                supabase.table("sports_live_posts").update({
                    "last_checked_at": now_mm.isoformat(),
                }).eq("match_key", m_key).execute()
                continue

            # Quota-safe: only use Football-Data.org for HT/FT checkpoints (no Tavily/Tipsomatic loop)
            if not fd_summary:
                supabase.table("sports_live_posts").update({
                    "last_checked_at": now_mm.isoformat(),
                }).eq("match_key", m_key).execute()
                continue

            st_up = fd_sig.upper()
            stage = "FT" if fd_fin else ("HT" if ("|PAUSED|" in st_up or "|HT|" in st_up) else "KO")
            if stage not in ("HT", "FT"):
                supabase.table("sports_live_posts").update({
                    "last_checked_at": now_mm.isoformat(),
                }).eq("match_key", m_key).execute()
                continue

            m_id_g = re.search(r"^fd:(\d+)\|", fd_sig)
            events_txt = _fetch_football_data_match_events(m_id_g.group(1)) if m_id_g else ""
            goal_lines = [
                ln.strip() for ln in (events_txt or "").splitlines()
                if ln.strip().startswith("- ⚽") or ln.strip().startswith("- 🟥")
            ]
            stage_lbl = "ပထမပိုင်းပြီးချိန် (HT)" if stage == "HT" else "ပွဲပြီးချိန် (FT)"
            stamp_mmt = now_mm.strftime("%H:%M MMT")
            events_block = ("\n" + "\n".join(goal_lines[:12])) if goal_lines else ""
            append_entry = (
                f"\n\n━━━━━━━━━━━━━━━"
                f"\n⏱️ {stage_lbl} ({stamp_mmt})"
                f"\n{fd_summary}{events_block}"
            ).strip()
            base_prev = (prev_msg or "").strip()
            if base_prev:
                new_msg = f"{base_prev}\n\n{append_entry}".strip()
            else:
                new_msg = f"⚽ {topic_lbl} — Live Tracker\n\n{append_entry}".strip()
            new_sig = f"{fd_sig}:{stage}"
            is_fin = (stage == "FT")
            if new_sig == prev_sig:
                supabase.table("sports_live_posts").update({
                    "last_checked_at": now_mm.isoformat(),
                }).eq("match_key", m_key).execute()
                continue

            if _update_fb_post_text(fb_post_id, new_msg):
                supabase.table("sports_live_posts").update({
                    "last_message": new_msg,
                    "last_signature": new_sig,
                    "is_tracking": (not is_fin),
                    "last_checked_at": now_mm.isoformat(),
                    "updated_at": now_mm.isoformat(),
                }).eq("match_key", m_key).execute()

                notify_token = (os.getenv("MAIN_BOT_TOKEN") or MAIN_BOT_TOKEN or SPORTS_BOT_TOKEN or "").strip()
                if notify_token and ADMIN_USER_ID:
                    status_txt = " (FT - Tracking stopped)" if is_fin else " (HT - Updated on FB)"
                    _send_telegram_text(notify_token, ADMIN_USER_ID, f"🔄 Live Update{status_txt}: {topic_lbl}\n\n{new_msg}")
            else:
                supabase.table("sports_live_posts").update({
                    "last_checked_at": now_mm.isoformat(),
                }).eq("match_key", m_key).execute()
        except Exception as e_item:
            print(f"[sports_worker] Live poll error ({topic_lbl}): {e_item}", flush=True)


_LAST_DAILY_RESULTS_DATE = ""
_LAST_ODDS_SLOT_KEY = ""


def _cleanup_old_prematch_odds_3d():
    if not supabase:
        return
    try:
        res = supabase.rpc("cleanup_old_sports_prematch_odds", {"keep_days": 3}).execute()
        print(f"[sports_worker] Cleaned old sports_prematch_odds (>3d): {res.data}", flush=True)
    except Exception as e:
        print(f"[sports_worker] Cleanup RPC warning: {e}", flush=True)


ALLOWED_PREMATCH_COMPETITIONS = (
    "Premier League", "La Liga", "Serie A", "Bundesliga", "Ligue 1",
    "FA Cup", "Carabao Cup", "EFL Cup", "Copa del Rey", "Coppa Italia",
    "DFB-Pokal", "DFB Pokal", "Coupe de France",
    "Champions League", "Europa League",
)


def _is_allowed_competition_line(line: str) -> bool:
    low = (line or "").lower()
    if any(bad in low for bad in ("league one", "league two", "serie b", "ligue 2", "segunda", "u21", "u23", "women")):
        return False
    return any(c.lower() in low for c in ALLOWED_PREMATCH_COMPETITIONS)


def _filter_allowed_odds_blob(blob: str) -> str:
    if not blob:
        return ""
    kept = []
    for raw in blob.splitlines():
        ln = raw.strip()
        if not ln:
            continue
        if _is_allowed_competition_line(ln):
            odds_vals = [float(x) for x in re.findall(r"\b(\d+\.\d{2})\b", ln)]
            if odds_vals and any(v > 30.0 for v in odds_vals[:3]):
                continue
            kept.append(ln)
    return "\n".join(kept)


def _refresh_unstarted_prematch_odds_for_date(d_str: str, now_mm: datetime, source_tag: str) -> int:
    raw_blob = _fetch_tipsomatic_day_odds(d_str, league_hint="Top 5 Leagues Cups UCL UEL")
    blob = _filter_allowed_odds_blob(raw_blob)
    if not blob:
        return 0
    saved = _cache_prematch_odds(
        d_str,
        blob,
        competition="Top5+Cups+UCL/UEL",
        source=source_tag,
        preserve_existing=False,
    )
    # Also refresh odds for existing unstarted rows (kickoff_mmt > now_mm and not is_finished)
    try:
        res = (
            supabase.table("sports_prematch_odds")
            .select("match_key, kickoff_mmt, is_finished, ft_score")
            .eq("match_date", d_str)
            .limit(120)
            .execute()
        )
        rows = res.data or []
        by_key = {}
        for ln in blob.splitlines():
            odds_m = re.findall(r"\b(\d+\.\d{2})\b", ln)
            if len(odds_m) < 3:
                continue
            head = re.split(r"\b\d+\.\d{2}\b", ln, maxsplit=1)[0]
            tm = re.search(r"([A-Za-z0-9 .\'\-]{2,35}?)\s+vs\s+([A-Za-z0-9 .\'\-]{2,35})", head, re.I)
            if tm:
                mk = _normalize_odds_match_key(tm.group(1), tm.group(2))
                by_key[mk] = (odds_m[0], odds_m[1], odds_m[2], ln)
        refreshed = 0
        for r in rows:
            if r.get("is_finished") or (r.get("ft_score") or "").strip():
                continue
            if _is_match_started_mmt(r.get("kickoff_mmt"), now_mm):
                continue
            mk = r.get("match_key")
            if mk in by_key:
                o1, ox, o2, raw_l = by_key[mk]
                supabase.table("sports_prematch_odds").update({
                    "odds_1": o1,
                    "odds_x": ox,
                    "odds_2": o2,
                    "raw_odds_text": raw_l[:240],
                    "source": source_tag,
                    "updated_at": now_mm.isoformat(),
                }).eq("match_date", d_str).eq("match_key", mk).execute()
                refreshed += 1
        return saved + refreshed
    except Exception as e:
        print(f"[sports_worker] Odds refresh warning ({d_str}): {e}", flush=True)
        return saved


def _poll_prematch_odds_cache():
    global _LAST_ODDS_SLOT_KEY
    if not supabase:
        return
    now_mm = _now_mm_dt()
    # Scheduled slots: 18:00 MMT initial collect, 21:00 MMT unstarted odds refresh
    if now_mm.hour == 18 and now_mm.minute < 20:
        slot = "1800"
        preserve = True
    elif now_mm.hour == 21 and now_mm.minute < 20:
        slot = "2100"
        preserve = False
    else:
        return

    slot_key = f"{now_mm.strftime('%Y-%m-%d')}_{slot}"
    if _LAST_ODDS_SLOT_KEY == slot_key:
        return
    _LAST_ODDS_SLOT_KEY = slot_key

    cur_d = now_mm.strftime("%Y-%m-%d")
    tom_d = (now_mm + timedelta(days=1)).strftime("%Y-%m-%d")
    for d_str in (cur_d, tom_d):
        if preserve:
            raw_blob = _fetch_tipsomatic_day_odds(d_str, league_hint="Top 5 Leagues Cups UCL UEL")
            blob = _filter_allowed_odds_blob(raw_blob)
            saved = _cache_prematch_odds(d_str, blob, competition="Top5+Cups+UCL/UEL", source="evening_precache_1800", preserve_existing=True) if blob else 0
        else:
            saved = _refresh_unstarted_prematch_odds_for_date(d_str, now_mm, "tipsomatic_2100")
        if saved:
            print(f"[sports_worker] [{slot_key}] Cached/refreshed {saved} odds rows for {d_str}", flush=True)

def _poll_daily_results_odds():
    global _LAST_DAILY_RESULTS_DATE
    if not supabase or not ADMIN_USER_ID:
        return
    now_mm = _now_mm_dt()
    if now_mm.hour < 7:
        return
    today_key = now_mm.strftime("%Y-%m-%d")
    if _LAST_DAILY_RESULTS_DATE == today_key:
        return

    try:
        day_start_utc = now_mm.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
        existing = (
            supabase.table("sports_media_jobs")
            .select("id, status")
            .eq("job_type", "results_odds")
            .gte("created_at", day_start_utc)
            .limit(10)
            .execute()
        )
        rows_ex = existing.data or []
        if any((r.get("status") in ("queued", "processing", "done", "published", "scheduled")) for r in rows_ex):
            _LAST_DAILY_RESULTS_DATE = today_key
            return

        yest_str = (now_mm - timedelta(days=1)).strftime("%Y-%m-%d")
        topic_txt = f"Premier League La Liga Serie A Bundesliga Ligue 1 Champions League Europa League Conference League FA Cup Carabao Cup Copa del Rey Coppa Italia DFB Pokal Coupe de France results {yest_str}"
        supabase.table("sports_media_jobs").insert({
            "requested_by": int(ADMIN_USER_ID),
            "topic": topic_txt[:250],
            "platforms": ["facebook"],
            "job_type": "results_odds",
            "status": "queued",
            "delivered": False,
            "updated_at": now_mm.isoformat(),
        }).execute()
        _LAST_DAILY_RESULTS_DATE = today_key
        _cleanup_old_prematch_odds_3d()
        print(f"[sports_worker] Enqueued daily 07:00 MMT results_odds job for {today_key}", flush=True)
    except Exception as e:
        print(f"[sports_worker] Daily results_odds enqueue error: {e}", flush=True)


async def _run_once_cycle():
    if not supabase:
        return
    await asyncio.to_thread(_process_due_scheduled_jobs)
    await asyncio.to_thread(_poll_prematch_odds_cache)
    await asyncio.to_thread(_poll_daily_results_odds)
    await asyncio.to_thread(_poll_tracked_live_matches)
    await asyncio.to_thread(_poll_breaking_news)
    res = await asyncio.to_thread(
        lambda: supabase.table("sports_media_jobs")
        .select("*")
        .eq("status", "queued")
        .order("id", desc=False)
        .limit(1)
        .execute()
    )
    rows = res.data or []
    print(f"[sports_worker] Queued jobs fetched: {len(rows)}", flush=True)
    if rows:
        await asyncio.to_thread(_process_one_job, rows[0])


async def _worker_loop(run_once: bool = False):
    print(f"[sports_worker] Loop started (run_once={run_once}).", flush=True)
    while True:
        try:
            await _run_once_cycle()
        except Exception as e:
            print(f"[sports_worker] Loop error: {e}", flush=True)
        if run_once:
            break
        await asyncio.sleep(8)


def main():
    run_once = (
        "--once" in os.sys.argv[1:]
        or os.getenv("SPORTS_WORKER_ONCE", "").strip().lower() in ("1", "true", "yes")
    )
    if not run_once:
        _start_health_server()
    print("[sports_worker] Starting Sports Media Worker...", flush=True)
    asyncio.run(_worker_loop(run_once=run_once))


if __name__ == "__main__":
    main()














