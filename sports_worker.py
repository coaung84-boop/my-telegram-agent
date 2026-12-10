import os
import re
import json
import time
import asyncio
import threading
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

TAVILY_API_KEY = (
    os.getenv("SPORTS_TAVILY_API_KEY", "").strip()
    or os.getenv("TAVILY_API_KEY", "").strip()
)

GEMINI_KEYS = [
    k.strip()
    for k in [
        os.getenv("SPORTS_GEMINI_API_KEY", ""),
        os.getenv("SPORTS_GEMINI_API_KEY_2", ""),
        os.getenv("GEMINI_API_KEY", ""),
    ]
    if k and k.strip()
]
# Deduplicate while preserving order
GEMINI_KEYS = list(dict.fromkeys(GEMINI_KEYS))

GEMINI_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
]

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


_ROTATION_CURSOR = 0


def _call_sports_ai(prompt: str, max_tokens: int = 4096) -> tuple[str, str]:
    global _ROTATION_CURSOR
    if not GEMINI_KEYS:
        return "", "Gemini keys not set"

    errors = []
    combos = [
        (model, k_idx, key_val)
        for model in GEMINI_MODELS
        for k_idx, key_val in enumerate(GEMINI_KEYS, start=1)
    ]
    n = len(combos)
    start = _ROTATION_CURSOR % n
    ordered = combos[start:] + combos[:start]

    for step, (model, k_idx, key_val) in enumerate(ordered):
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key_val}"
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.65,
                    "maxOutputTokens": max_tokens,
                },
            }
            r = requests.post(url, json=payload, timeout=60)
            if r.status_code == 200:
                parts = (((r.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
                txt = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
                if txt:
                    _ROTATION_CURSOR = (_ROTATION_CURSOR + step + 1) % n
                    return txt, ""
                msg = f"{model}(K{k_idx}): 200 OK but empty text"
                print(f"[sports_worker] {msg}", flush=True)
                errors.append(msg)
            else:
                msg = f"{model}(K{k_idx}) HTTP {r.status_code}: {r.text[:160]}"
                print(f"[sports_worker] {msg}", flush=True)
                errors.append(msg)
        except Exception as e:
            msg = f"{model}(K{k_idx}) error: {type(e).__name__}: {str(e)[:160]}"
            print(f"[sports_worker] {msg}", flush=True)
            errors.append(msg)

    _ROTATION_CURSOR = (_ROTATION_CURSOR + 1) % n
    return "", " | ".join(errors)


def _search_bucket_rich(
    query: str,
    domains: list[str],
    time_range: str = "week",
    max_results: int = 6,
    label: str = "Src",
    snippet_len: int = 750,
) -> str:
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
                lines.append(f"{idx}. [{label}] {title}: {content[:snippet_len]} ({url})")
        return "\n".join(lines)
    except Exception as e:
        print(f"[sports_worker] Tavily search error ({label}): {e}", flush=True)
        return ""


def _collect_sports_bundle(topic: str, mode: str = "preview") -> dict:
    cur_date = _now_mm_dt().strftime("%Y-%m-%d")
    mode_norm = _normalize_mode(mode)

    mode_queries = {
        "preview": (
            f"{topic} match preview fixtures schedule lineup injury form standings {cur_date}",
            f"{topic} head to head team news tactics stats key players prediction {cur_date}",
        ),
        "post": (
            f"{topic} match result score report analysis stats goalscorers player ratings {cur_date}",
            f"{topic} post match reaction turning point tactics performance standings {cur_date}",
        ),
        "news": (
            f"{topic} latest news team update squad injury suspension fixtures results {cur_date}",
            f"{topic} club news manager update upcoming match stats standings {cur_date}",
        ),
        "transfers": (
            f"{topic} transfer news rumors deal signed bid target window {cur_date}",
            f"{topic} transfer update contract loan fee player news {cur_date}",
        ),
        "daily": (
            f"{topic} football news results scores headlines fixtures today {cur_date}",
            f"{topic} top stories standings match reports stats news {cur_date}",
        ),
        "debate": (
            f"{topic} match form debate strengths weaknesses stats comparison {cur_date}",
            f"{topic} results fixtures head to head team news verdict {cur_date}",
        ),
    }
    q_ls, q_ex = mode_queries.get(mode_norm, mode_queries["preview"])

    ls_1 = _search_bucket_rich(q_ls, [LIVESCORE_DOMAIN], "week", 7, "LiveScore-Main", 750)
    ls_2 = _search_bucket_rich(f"{topic} scores fixtures results news {cur_date}", [LIVESCORE_DOMAIN], "month", 6, "LiveScore-ScoresNews", 650)
    ls_3 = _search_bucket_rich(f"{topic} predictions standings form stats {cur_date}", [LIVESCORE_DOMAIN], "month", 5, "LiveScore-StatsForm", 650)
    livescore_txt = "\n".join([x for x in (ls_1, ls_2, ls_3) if x])

    ex_1 = _search_bucket_rich(q_ex, EXTRA_SPORTS_DOMAINS, "week", 7, f"Sports-{mode_norm.upper()}", 750)
    ex_2 = _search_bucket_rich(f"{topic} stats analysis lineup injury news {cur_date}", EXTRA_SPORTS_DOMAINS, "month", 6, "Sports-DeepStats", 650)
    extra_txt = "\n".join([x for x in (ex_1, ex_2) if x])

    return {
        "date": cur_date,
        "mode": mode_norm,
        "livescore": livescore_txt or "LiveScore data မတွေ့ပါ။",
        "extra": extra_txt or "အပို sports source data မတွေ့ပါ။",
    }


def _build_media_package(topic: str, platforms: list[str], bundle: dict, mode: str = "preview") -> dict:
    now_str = _now_mm_str()
    mode_norm = _normalize_mode(mode)
    target_platform = _normalize_single_platform(platforms)

    mode_instructions = {
        "preview": (
            "ပွဲကြို (Match Preview) ကဏ္ဍအတွက် အချက်အလက်စုံစုံနဲ့ ထိထိမိမိ ရေးပါ။ "
            "ပွဲရက်/အချိန်/ကွင်း/ပြိုင်ပွဲ၊ လက်ရှိ ဖောင်နှင့် မကြာသေးမီက ပွဲရလဒ်များ၊ "
            "H2H ရလဒ်များနှင့် အရင် ထိပ်တိုက်တွေ့ဆုံမှု သမိုင်းအချက်အလက်များ၊ "
            "ကစားကွက်နှင့် နည်းဗျူဟာ သုံးသပ်ချက် (တိုက်စစ်/ခံစစ်/ကွင်းလယ် နှိုင်းယှဉ်ချက်၊ သတင်း/ဒဏ်ရာ အခြေအနေ) "
            "နှင့် ခန့်မှန်းရလဒ် (Prediction) တို့ကို ရှင်းလင်းပြတ်သားစွာ ဖော်ပြပါ။ "
            "နိဒါန်း/နိဂုံး စကားပိုတွေကို တိုတိုတုတ်တုတ် ထားပါ။"
        ),
        "post": (
            "ပွဲပြီး သုံးသပ်ချက် (Post-Match Analysis) ကဏ္ဍအတွက် အသေးစိတ် ဝေဝေဆာဆာ ရေးပါ။ "
            "ပွဲရလဒ်၊ ဂိုးသွင်းသူ/အဓိက ဖြစ်ရပ်များ၊ ပွဲအတွင်း အလှည့်အပြောင်းများ (Turning Points)၊ "
            "စွမ်းဆောင်ရည်/ကိန်းဂဏန်း သုံးသပ်ချက်၊ အသင်းနှစ်သင်း၏ အားသာချက်/အားနည်းချက် နှင့် "
            "နောက်ဆက်တွဲ သက်ရောက်မှုများကို ခေါင်းစဉ်ခွဲများဖြင့် စုံလင်စွာ ရေးပါ။"
        ),
        "news": (
            "အသင်း/ခေါင်းစဉ် နောက်ဆုံးရ သတင်းစုံ (Latest News) ကဏ္ဍအတွက် အသေးစိတ် ဝေဝေဆာဆာ ရေးပါ။ "
            "သက်ဆိုင်ရာ အသင်း/ခေါင်းစဉ်နှင့် တိုက်ရိုက်သက်ဆိုင်သော နောက်ဆုံးရ သတင်းအချက်အလက်များ၊ "
            "လတ်တလော ပွဲရလဒ်/ပွဲစဉ်များ၊ ကစားသမား/နည်းပြ/အသင်း အခြေအနေများ နှင့် "
            "သုံးသပ်ချက်များကို ကဏ္ဍခွဲများဖြင့် အပြည့်အစုံ စုစည်းဖော်ပြပါ။"
        ),
        "transfers": (
            "အပြောင်းအရွှေ့ သတင်း (Transfer News) ကဏ္ဍအတွက် အသေးစိတ် ဝေဝေဆာဆာ ရေးပါ။ "
            "လက်ရှိ ထွက်ပေါ်နေသော အပြောင်းအရွှေ့ သတင်းများ၊ ပစ်မှတ်/စိတ်ဝင်စားခံနေရသည့် ကစားသမားများ၊ "
            "သတင်းရင်းမြစ်/အခြေအနေ၊ အသင်း၏ လိုအပ်ချက်နှင့် ကိုက်ညီမှု/ဖြစ်နိုင်ခြေ သုံးသပ်ချက်ကို "
            "အချက်အလက်စုံစွာ ဖော်ပြပါ။"
        ),
        "daily": (
            "နေ့စဉ် ထူးခြားသတင်းများ (Daily Highlights) ကဏ္ဍအတွက် အသေးစိတ် ဝေဝေဆာဆာ ရေးပါ။ "
            "ယနေ့/မကြာသေးမီက ထူးခြားသော ဘောလုံးသတင်းများ၊ အဓိက ပွဲရလဒ်များ၊ "
            "အချက်အလက်/ကိန်းဂဏန်းများ နှင့် သုံးသပ်ချက်များကို ကဏ္ဍခွဲများဖြင့် စုံလင်စွာ ဖော်ပြပါ။"
        ),
        "debate": (
            "နှစ်ဖက် အမြင်ဆွေးနွေးခန်း (Debate) ကဏ္ဍအတွက် အသေးစိတ် ဝေဝေဆာဆာ ရေးပါ။ "
            "ပေးထားသော data၊ ဖောင်၊ ရလဒ်နှင့် ကိန်းဂဏန်းများကို အခြေခံ၍ "
            "နှစ်ဖက် အမြင်/အကြောင်းပြချက်များ၊ အချက်အလက် နှိုင်းယှဉ်ချက်များ နှင့် "
            "သုံးသပ်ချက်ကို ရှင်းလင်းပြတ်သားစွာ ဖော်ပြပါ။"
        ),
    }

    platform_instructions = {
        "facebook": (
            "Platform က Facebook သီးသန့်ဖြစ်သည်။ "
            "ဆွဲဆောင်မှုရှိသော ခေါင်းစဉ်၊ ကဏ္ဍခွဲများ၊ data/stats/form/analysis အချက်အလက် အပြည့်အစုံ နှင့် "
            "စာဖတ်သူများ ဆွေးနွေးနိုင်မည့် မေးခွန်း/နိဂုံး ပါဝင်သော ရှည်လျားပြည့်စုံသည့် Facebook post တစ်ခုတည်းကို မြန်မာဘာသာဖြင့် ရေးပါ။"
        ),
        "tiktok": (
            "Platform က TikTok သီးသန့်ဖြစ်သည်။ "
            "Short video script ပုံစံ (Hook + data/stats/analysis အချက်အလက် ပြည့်စုံသော အပိုင်းများ + CTA) ဖြင့် "
            "သွက်လက်ပြည့်စုံစွာ မြန်မာဘာသာဖြင့် ရေးပါ။"
        ),
        "youtube": (
            "Platform က YouTube သီးသန့်ဖြစ်သည်။ "
            "Video script / detailed outline ပုံစံ (Intro + အပိုင်းခွဲ အသေးစိတ် data/stats/analysis ဆွေးနွေးချက်များ + Conclusion) ဖြင့် "
            "ပြည့်စုံဝေဝေဆာဆာ မြန်မာဘာသာဖြင့် ရေးပါ။"
        ),
    }

    prompt = f"""
သင်သည် 'သင်ဇာ (Thinzar)' အမည်ရှိ အားကစား Media Broadcaster & Content Producer ဖြစ်သည်။
လက်ရှိအချိန်: {now_str}
Topic / အကြောင်းအရာ: "{topic}"
Selected Mode: {mode_norm}
Target Platform (SINGLE PLATFORM ONLY): {target_platform}

Mode ညွှန်ကြားချက်:
{mode_instructions.get(mode_norm, mode_instructions["preview"])}

Platform ညွှန်ကြားချက်:
{platform_instructions.get(target_platform, platform_instructions["facebook"])}

[LiveScore Data]:
{bundle["livescore"]}

[Additional Sports Sources Data]:
{bundle["extra"]}

စည်းမျဉ်းများ:
1. အခြား platform များအတွက် script/draft များ မရေးပါနှင့်။ "{target_platform}" တစ်ခုတည်းအတွက်သာ ထုတ်ပေးပါ။
2. Topic / အသင်း / ပွဲစဉ်နှင့် တိုက်ရိုက်မသက်ဆိုင်သော အခြားအသင်း/ပွဲစဉ်/ကစားသမား သတင်းများကို ရောမထည့်ပါနှင့်။
3. Data ထဲတွင် ပါဝင်သော ရလဒ်၊ ဖောင်၊ အချက်အလက်၊ ကိန်းဂဏန်းနှင့် အကြောင်းအရာများကို အခြေခံ၍ အသေးစိတ် ခွဲခြမ်းစိတ်ဖြာ ရေးသားပါ။ Data ထဲတွင် မပါသော ရလဒ်/ကိန်းဂဏန်းကို လုပ်ကြံမရေးပါနှင့်။
4. အတိုချုပ် မရေးပါနှင့် — ကဏ္ဍခွဲများ၊ အချက်အလက်များ၊ နှိုင်းယှဉ်ချက်များနှင့် သုံးသပ်ချက်များကို ဝေဝေဆာဆာ ပြည့်စုံစွာ ရေးပါ။
5. ** နှင့် [Verified]/[Deduced]/[Unverified] များ မသုံးပါနှင့်။ 'မောင်' ဟု မသုံးပါနှင့်။
6. JSON format တစ်ခုတည်းဖြင့် အောက်ပါ key နှစ်ခုသာ ပြန်ဖြေပါ:
{{
  "content": "...",
  "media_prompts": ["..."]
}}
"""
    raw, ai_err = _call_sports_ai(prompt, max_tokens=4096)
    if not raw.strip():
        raise RuntimeError(ai_err or "All AI providers returned empty response")

    cleaned = re.sub(r"^```(?:json)?\s*\n?", "", raw)
    cleaned = re.sub(r"\n?```\s*$", "", cleaned).strip()

    content_text = ""
    media_prompts = []
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            content_text = str(parsed.get("content") or "").strip()
            if not content_text:
                for k in ("debate", "facebook", "tiktok", "youtube"):
                    if parsed.get(k):
                        content_text = str(parsed.get(k) or "").strip()
                        break
            if isinstance(parsed.get("media_prompts"), list):
                media_prompts = parsed.get("media_prompts")
    except Exception as e:
        print(f"[sports_worker] JSON parse warning, using raw text: {e}", flush=True)

    if not content_text:
        content_text = cleaned

    return {
        "platform": target_platform,
        "mode": mode_norm,
        "content": content_text,
        "debate": content_text if mode_norm == "debate" else "",
        "facebook": content_text if target_platform == "facebook" else "",
        "tiktok": content_text if target_platform == "tiktok" else "",
        "youtube": content_text if target_platform == "youtube" else "",
        "media_prompts": media_prompts,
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

        plat_icons = {
            "facebook": "📘 Facebook",
            "tiktok": "🎵 TikTok",
            "youtube": "▶️ YouTube",
        }
        plat_label = plat_icons.get(single_platform, single_platform.title())
        full_msg = (
            f"⚽ Sports Media Job #{job_id} ပြီးစီးပါပြီ\n"
            f"• Topic: {topic}\n"
            f"• Mode: {mode}\n"
            f"• Platform: {plat_label}\n\n"
            f"{pkg['content']}"
        ).strip()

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






