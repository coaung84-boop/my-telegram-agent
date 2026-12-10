import os
import re
import json
import time
import asyncio
from datetime import datetime, timezone, timedelta
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from supabase import create_client
from tavily import TavilyClient
import requests

MM_TZ = timezone(timedelta(hours=6, minutes=30))
MYANMAR_WEEKDAYS = ["တနင်္လာ", "အင်္ဂါ", "ဗုဒ္ဓဟူး", "ကြာသပတေး", "သောကြာ", "စနေ", "တနင်္ဂနွေ"]

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip()
SUPABASE_KEY = (
    os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    or os.getenv("SUPABASE_KEY", "").strip()
    or os.getenv("SUPABASE_ANON_KEY", "").strip()
)

SPORTS_BOT_TOKEN = os.getenv("SPORTS_BOT_TOKEN", "").strip()
MAIN_BOT_TOKEN = os.getenv("MAIN_BOT_TOKEN", "").strip()
ADMIN_USER_ID = os.getenv("ADMIN_USER_ID", "").strip()

GEMINI_API_KEY = (os.getenv("SPORTS_GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY") or "").strip()
GROQ_API_KEY = (os.getenv("SPORTS_GROQ_API_KEY") or os.getenv("GROQ_API_KEY") or "").strip()
OPENROUTER_API_KEY = (os.getenv("SPORTS_OPENROUTER_API_KEY") or os.getenv("OPENROUTER_API_KEY") or "").strip()
TAVILY_API_KEY = (os.getenv("SPORTS_TAVILY_API_KEY") or os.getenv("TAVILY_API_KEY") or "").strip()

LIVESCORE_DOMAIN = (os.getenv("LIVESCORE_DOMAIN") or "livescore.com").strip()
EXTRA_SPORTS_DOMAINS = [
    "bbc.com",
    "theguardian.com",
    "skysports.com",
    "espn.com",
    "fotmob.com",
    "sofascore.com",
    "football.london",
    "90min.com",
]

supabase = create_client(SUPABASE_URL, SUPABASE_KEY) if (SUPABASE_URL and SUPABASE_KEY) else None
tavily_client = TavilyClient(api_key=TAVILY_API_KEY) if TAVILY_API_KEY else None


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
    import threading
    threading.Thread(target=server.serve_forever, daemon=True).start()


def _now_mm_dt() -> datetime:
    return datetime.now(MM_TZ)


def _now_mm_str() -> str:
    now_mm = _now_mm_dt()
    return now_mm.strftime(f"%Y-%m-%d ({MYANMAR_WEEKDAYS[now_mm.weekday()]}) %H:%M MMT (+06:30)")


def _call_sports_ai(prompt: str) -> tuple[str, str]:
    errors = []

    if GROQ_API_KEY:
        try:
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
                json={
                    "model": "llama-3.3-70b-versatile",
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.65,
                },
                timeout=45,
            )
            if r.status_code == 200:
                txt = ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                if txt.strip():
                    return txt.strip(), ""
                errors.append("Groq: 200 OK but empty content")
            else:
                msg = f"Groq HTTP {r.status_code}: {r.text[:180]}"
                print(f"[sports_worker] {msg}", flush=True)
                errors.append(msg)
        except Exception as e:
            msg = f"Groq error: {type(e).__name__}: {str(e)[:180]}"
            print(f"[sports_worker] {msg}", flush=True)
            errors.append(msg)
    else:
        errors.append("Groq: key not set")

    if OPENROUTER_API_KEY:
        try:
            r = requests.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"},
                json={
                    "model": "deepseek/deepseek-chat-v3-0324:free",
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.65,
                },
                timeout=45,
            )
            if r.status_code == 200:
                txt = ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                if txt.strip():
                    return txt.strip(), ""
                errors.append("OpenRouter: 200 OK but empty content")
            else:
                msg = f"OpenRouter HTTP {r.status_code}: {r.text[:180]}"
                print(f"[sports_worker] {msg}", flush=True)
                errors.append(msg)
        except Exception as e:
            msg = f"OpenRouter error: {type(e).__name__}: {str(e)[:180]}"
            print(f"[sports_worker] {msg}", flush=True)
            errors.append(msg)
    else:
        errors.append("OpenRouter: key not set")

    if GEMINI_API_KEY:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
            r = requests.post(
                url,
                json={"contents": [{"parts": [{"text": prompt}]}]},
                timeout=45,
            )
            if r.status_code == 200:
                parts = (((r.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
                txt = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
                if txt:
                    return txt, ""
                errors.append("Gemini: 200 OK but empty text")
            else:
                msg = f"Gemini HTTP {r.status_code}: {r.text[:180]}"
                print(f"[sports_worker] {msg}", flush=True)
                errors.append(msg)
        except Exception as e:
            msg = f"Gemini error: {type(e).__name__}: {str(e)[:180]}"
            print(f"[sports_worker] {msg}", flush=True)
            errors.append(msg)
    else:
        errors.append("Gemini: key not set")

    return "", " | ".join(errors)

def _search_bucket(query: str, domains: list[str], time_range: str = "week", max_results: int = 5, label: str = "Src") -> str:
    if not tavily_client or not domains:
        return ""
    try:
        res = tavily_client.search(
            query=query,
            topic="news",
            search_depth="basic",
            time_range=time_range,
            include_domains=domains,
            max_results=max_results,
        )
        lines = []
        for idx, r in enumerate((res.get("results") or [])[:max_results], start=1):
            title = (r.get("title") or "").strip()
            content = re.sub(r"\s+", " ", (r.get("content") or "").strip())
            url = (r.get("url") or "").strip()
            if title or content:
                lines.append(f"{idx}. [{label}] {title}: {content[:320]} ({url})")
        return "\n".join(lines)
    except Exception as e:
        print(f"[sports_worker] Tavily search error ({label}): {e}", flush=True)
        return ""


def _collect_sports_bundle(topic: str) -> dict:
    cur_date = _now_mm_dt().strftime("%Y-%m-%d")
    ls_1 = _search_bucket(f"{topic} {cur_date} results scores form match", [LIVESCORE_DOMAIN], "month", 5, "LiveScore-Past")
    ls_2 = _search_bucket(f"{topic} {cur_date} fixtures preview live score", [LIVESCORE_DOMAIN], "week", 5, "LiveScore-Live")
    livescore_txt = "\n".join([x for x in (ls_1, ls_2) if x])

    extra_txt = ""
    if len(livescore_txt.strip()) < 220:
        ex_1 = _search_bucket(f"{topic} {cur_date} match preview injury team news", EXTRA_SPORTS_DOMAINS, "week", 6, "Sports-News")
        ex_2 = _search_bucket(f"{topic} head to head form rumor lineup", EXTRA_SPORTS_DOMAINS, "month", 4, "Sports-Buzz")
        extra_txt = "\n".join([x for x in (ex_1, ex_2) if x])

    return {
        "date": cur_date,
        "livescore": livescore_txt or "LiveScore data မလုံလောက်ပါ။",
        "extra": extra_txt or "အပို sports source data မလိုအပ်ပါ သို့မဟုတ် မတွေ့ပါ။",
    }

def _build_media_package(topic: str, platforms: list[str], bundle: dict) -> dict:
    now_str = _now_mm_str()
    plat_list = ", ".join(platforms or ["facebook", "tiktok", "youtube"])
    prompt = f"""
သင်သည် 'သင်ဇာ (Thinzar)' အမည်ရှိ အားကစား Media Broadcaster & Content Producer ဖြစ်သည်။
လက်ရှိအချိန်: {now_str}
Topic / ပွဲစဉ်: "{topic}"
Target Platforms: {plat_list}

အောက်ပါ LiveScore နှင့် Sports Source Data များကို အခြေခံ၍ JSON format တစ်ခုတည်းဖြင့် ပြန်ဖြေပါ။
အမေး-အဖြေ ပုံစံမဟုတ်ဘဲ နှစ်သင်းဘက်က အပြန်အလှန် အကြိတ်အနယ် Debate ဆွေးနွေးကြသည့် ပုံစံနှင့် နောက်ဆုံး ဖြစ်နိုင်ဖွယ် ရလဒ် အကြံပြုချက်ကို ထည့်သွင်းပါ။

[LiveScore Data]:
{bundle["livescore"]}

[Additional Sports Sources Data]:
{bundle["extra"]}

JSON keys များ:
- "debate": နှစ်သင်း အပြန်အလှန် ဆွေးနွေးခန်း (Debate) + ဖြစ်နိုင်ဖွယ် ရလဒ် အကြံပြုချက် (မြန်မာဘာသာ၊ ရှင်းလင်းသွက်လက်စွာ)
- "facebook": Facebook post စာသား (ဆွဲဆောင်မှုရှိသော ခေါင်းစဉ် + debate အနှစ်ချုပ် + comment မေးခွန်း)
- "tiktok": TikTok / Reels 30-45s short script (Hook + အချက် ၃ ချက် + CTA)
- "youtube": YouTube video script outline (Intro + Debate segments + Verdict)
- "media_prompts": ပုံ/ဗီဒီယို ဖန်တီးရန် prompt ၂-၃ ခု (string array)

စည်းမျဉ်း:
- Data ထဲတွင် မပါသော ရလဒ်/ကိန်းဂဏန်းကို လုပ်ကြံမရေးပါနှင့်။
- ** နှင့် [Verified]/[Deduced]/[Unverified] များ မသုံးပါနှင့်။ 'မောင်' ဟု မသုံးပါနှင့်။
"""
    raw, ai_err = _call_sports_ai(prompt)
    if not raw.strip():
        raise RuntimeError(ai_err or "All AI providers returned empty response")

    cleaned = re.sub(r"^```(?:json)?\s*\n?", "", raw)
    cleaned = re.sub(r"\n?```\s*$", "", cleaned).strip()

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return {
                "debate": str(parsed.get("debate") or "").strip(),
                "facebook": str(parsed.get("facebook") or "").strip(),
                "tiktok": str(parsed.get("tiktok") or "").strip(),
                "youtube": str(parsed.get("youtube") or "").strip(),
                "media_prompts": parsed.get("media_prompts") if isinstance(parsed.get("media_prompts"), list) else [],
            }
    except Exception as e:
        print(f"[sports_worker] JSON parse warning, using raw text: {e}", flush=True)

    return {
        "debate": cleaned,
        "facebook": "",
        "tiktok": "",
        "youtube": "",
        "media_prompts": [],
    }

def _send_telegram_text(bot_token: str, chat_id: str | int, text: str):
    if not bot_token or not chat_id or not text:
        return
    clean = text.strip()
    for i in range(0, len(clean), 3800):
        chunk = clean[i:i + 3800]
        try:
            requests.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json={"chat_id": str(chat_id), "text": chunk},
                timeout=15,
            )
        except Exception as e:
            print(f"[sports_worker] Telegram send error: {e}", flush=True)


def _process_one_job(job: dict):
    job_id = job.get("id")
    topic = (job.get("topic") or "").strip() or "football match preview"
    platforms = job.get("platforms") or ["facebook", "tiktok", "youtube"]
    req_by = job.get("requested_by") or ADMIN_USER_ID
    now_iso = _now_mm_dt().isoformat()

    print(f"[sports_worker] Processing job #{job_id}: {topic!r}", flush=True)
    supabase.table("sports_media_jobs").update({
        "status": "processing",
        "updated_at": now_iso,
    }).eq("id", job_id).execute()

    try:
        bundle = _collect_sports_bundle(topic)
        pkg = _build_media_package(topic, platforms, bundle)

        supabase.table("sports_media_jobs").update({
            "status": "done",
            "updated_at": _now_mm_dt().isoformat(),
            "source_bundle": bundle,
            "output_debate": pkg["debate"],
            "output_facebook": pkg["facebook"],
            "output_tiktok": pkg["tiktok"],
            "output_youtube": pkg["youtube"],
            "media_prompts": pkg["media_prompts"],
            "delivered": True,
        }).eq("id", job_id).execute()

        summary_parts = [f"⚽ Sports Media Job #{job_id} ပြီးစီးပါပြီ ({topic})\n"]
        if pkg["debate"]:
            summary_parts.append(f"🔥 Debate & Verdict:\n{pkg['debate']}\n")
        if pkg["facebook"]:
            summary_parts.append(f"📘 Facebook Draft:\n{pkg['facebook']}\n")
        if pkg["tiktok"]:
            summary_parts.append(f"🎵 TikTok Script:\n{pkg['tiktok']}\n")
        if pkg["youtube"]:
            summary_parts.append(f"▶️ YouTube Outline:\n{pkg['youtube']}")

        full_msg = "\n".join(summary_parts).strip()
        notify_token = MAIN_BOT_TOKEN or SPORTS_BOT_TOKEN
        if notify_token and req_by:
            _send_telegram_text(notify_token, req_by, full_msg)

        print(f"[sports_worker] Done job #{job_id}", flush=True)
    except Exception as e:
        err_txt = f"{type(e).__name__}: {str(e)[:300]}"
        print(f"[sports_worker] Failed job #{job_id}: {err_txt}", flush=True)
        supabase.table("sports_media_jobs").update({
            "status": "failed",
            "updated_at": _now_mm_dt().isoformat(),
            "error_log": err_txt,
        }).eq("id", job_id).execute()

        notify_token = SPORTS_BOT_TOKEN or MAIN_BOT_TOKEN
        if notify_token and req_by:
            _send_telegram_text(
                notify_token,
                req_by,
                f"❌ Sports Media Job #{job_id} မအောင်မြင်ပါ ({topic})\nအကြောင်းရင်း: {err_txt}",
            )

async def _worker_loop():
    print("[sports_worker] Loop started.", flush=True)
    while True:
        try:
            if supabase:
                res = await asyncio.to_thread(
                    lambda: supabase.table("sports_media_jobs")
                    .select("*")
                    .eq("status", "queued")
                    .order("created_at", desc=False)
                    .limit(1)
                    .execute()
                )
                rows = res.data or []
                if rows:
                    await asyncio.to_thread(_process_one_job, rows[0])
        except Exception as e:
            print(f"[sports_worker] Loop error: {e}", flush=True)
        await asyncio.sleep(8)


def main():
    _start_health_server()
    print("[sports_worker] Starting Sports Media Worker...", flush=True)
    asyncio.run(_worker_loop())


if __name__ == "__main__":
    main()








