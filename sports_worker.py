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

SUPABASE_URL = (
    os.getenv("SPORTS_SUPABASE_URL", "").strip()
    or os.getenv("SUPABASE_URL", "").strip()
)
SUPABASE_KEY = (
    os.getenv("SPORTS_SUPABASE_SERVICE_ROLE_KEY", "").strip()
    or os.getenv("SPORTS_SUPABASE_KEY", "").strip()
    or os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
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
        os.getenv("SPORTS_GEMINI_API_KEY_3", ""),
        os.getenv("SPORTS_GEMINI_API_KEY_4", ""),
        os.getenv("SPORTS_GEMINI_API_KEY_5", ""),
        os.getenv("GEMINI_API_KEY", ""),
    ]
    if k and k.strip()
]
# Deduplicate while preserving order
GEMINI_KEYS = list(dict.fromkeys(GEMINI_KEYS))

GEMINI_MODELS = [
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-3.5-flash-lite",
]

LIVESCORE_DOMAIN = (os.getenv("LIVESCORE_DOMAIN") or "livescore.com").strip()
EXTRA_SPORTS_DOMAINS = [
    "premierleague.com",
    "tntsports.co.uk",
    "bbc.com",
    "theguardian.com",
    "skysports.com",
    "espn.com",
    "fotmob.com",
    "sofascore.com",
    "football.london",
    "90min.com",
    "sportsmole.co.uk",
    "whoscored.com",
    "themastermindsite.com",
    "tacticalfootballanalysis.com",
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
        "predictions": "predictions",
        "prediction": "predictions",
        "predict": "predictions",
        "picks": "predictions",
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
_BAD_SPORTS_KEYS: dict[int, float] = {}


def _call_sports_ai(prompt: str, max_tokens: int = 6144) -> tuple[str, str]:
    global _ROTATION_CURSOR
    if not GEMINI_KEYS:
        return "", "Gemini keys not set"

    now_m = time.monotonic()
    expired_k = [idx for idx, exp in _BAD_SPORTS_KEYS.items() if exp <= now_m]
    for idx in expired_k:
        _BAD_SPORTS_KEYS.pop(idx, None)

    errors = []
    combos = [
        (model, k_idx, key_val)
        for model in GEMINI_MODELS
        for k_idx, key_val in enumerate(GEMINI_KEYS, start=1)
        if k_idx not in _BAD_SPORTS_KEYS
    ]
    if not combos:
        _BAD_SPORTS_KEYS.clear()
        combos = [
            (model, k_idx, key_val)
            for model in GEMINI_MODELS
            for k_idx, key_val in enumerate(GEMINI_KEYS, start=1)
        ]

    n = len(combos)
    start = _ROTATION_CURSOR % n
    ordered = combos[start:] + combos[:start]
    deadline = time.monotonic() + 85.0
    capped_max_tokens = min(int(max_tokens or 6144), 6144)

    for step, (model, k_idx, key_val) in enumerate(ordered):
        if time.monotonic() > deadline:
            errors.append("AI fallback time budget reached")
            break
        if k_idx in _BAD_SPORTS_KEYS:
            continue
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key_val}"
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.45,
                    "maxOutputTokens": capped_max_tokens,
                },
            }
            r = requests.post(url, json=payload, timeout=35)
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
                low_err = (r.text or "").lower()
                if r.status_code in (400, 403) and any(w in low_err for w in ("api_key_invalid", "api key not valid", "permission_denied")):
                    _BAD_SPORTS_KEYS[k_idx] = time.monotonic() + 1800
                msg = f"{model}(K{k_idx}) HTTP {r.status_code}: {r.text[:160]}"
                print(f"[sports_worker] {msg}", flush=True)
                errors.append(msg)
        except Exception as e:
            msg = f"{model}(K{k_idx}) error: {type(e).__name__}: {str(e)[:160]}"
            print(f"[sports_worker] {msg}", flush=True)
            errors.append(msg)

    _ROTATION_CURSOR = (_ROTATION_CURSOR + 1) % n
    return "", " | ".join(errors[-6:])

def _fetch_tipsomatic_deep_stats(url: str) -> str:
    if not url or not url.startswith("http") or "tipsomatic.com" not in url.lower():
        return ""
    try:
        r = requests.get(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "en-US,en;q=0.9",
            },
            timeout=8,
        )
        if r.status_code != 200 or not r.text:
            return ""
        txt = re.sub(r"<script.*?>.*?</script>|<style.*?>.*?</style>|<[^>]+>", " ", r.text, flags=re.S | re.I)
        txt = re.sub(r"\s+", " ", txt).strip()
        stat_patterns = [
            r"(?:Goals For|Goals Against|Average Scored|Average Conceded|Matches Scored|Matches Conceded|Both Teams to Score|Over 1\.5|Over 2\.5|Over 3\.5|Home Win|Away Win|Goals per Game)\s*[:\-]?\s*[0-9.% ]{1,35}",
            r"(?:Standard 1X2|Double Chance|Over/Under|Both Teams to Score)\s*(?:bet365)?\s*[0-9. ]{1,30}",
        ]
        found = []
        seen = set()
        for pat in stat_patterns:
            for m in re.finditer(pat, txt, flags=re.I):
                item = re.sub(r"\s+", " ", m.group(0)).strip()
                key = item.lower()
                if item and key not in seen:
                    seen.add(key)
                    found.append(item)
                if len(found) >= 18:
                    break
            if len(found) >= 18:
                break
        return " | ".join(found)[:1200]
    except Exception:
        return ""


def _fetch_tipsomatic_day_odds(date_str: str, league_hint: str = "") -> str:
    if not date_str:
        return ""
    url = f"https://tipsomatic.com/games/date-{date_str}"
    try:
        r = requests.get(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "en-US,en;q=0.9",
            },
            timeout=10,
        )
        if r.status_code != 200 or not r.text:
            return ""
        txt = re.sub(r"<script.*?>.*?</script>|<style.*?>.*?</style>|<[^>]+>", " ", r.text, flags=re.S | re.I)
        txt = re.sub(r"\s+", " ", txt).strip()
        pairs = []
        seen = set()
        for m in re.finditer(
            r"(?:^|(?<=\s))([A-Za-z0-9 .'\-&/]{2,28}?)\s+(?:\d{1,2}:\d{2}\s+)?([A-Za-z0-9 .'\-&/]{2,28}?)\s+(\d+\.\d{1,2})\s+(\d+\.\d{1,2})\s+(\d+\.\d{1,2})(?=\s|$)",
            txt,
        ):
            h_team = re.sub(r"^.*?(\b[A-Z][A-Za-z0-9 .'\-&/]{1,26})$", r"\1", m.group(1)).strip()
            a_team = m.group(2).strip()
            o1, ox, o2 = m.group(3), m.group(4), m.group(5)
            key = f"{h_team.lower()}|{a_team.lower()}"
            if (
                h_team
                and a_team
                and h_team.lower() != a_team.lower()
                and not re.fullmatch(r"\d+(?:\.\d+)?", h_team)
                and not re.fullmatch(r"\d+(?:\.\d+)?", a_team)
                and key not in seen
            ):
                seen.add(key)
                pairs.append(f"{h_team} vs {a_team}: 1={o1}, X={ox}, 2={o2}")
        prefix = f"[{league_hint}] " if league_hint else ""
        return (prefix + " | ".join(pairs[:35])).strip()
    except Exception:
        return ""

def _fetch_page_odds_hint(url: str) -> str:
    if not url or not url.startswith("http"):
        return ""
    try:
        r = requests.get(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                )
            },
            timeout=6,
        )
        if r.status_code != 200 or not r.text:
            return ""
        txt = re.sub(r"<script.*?>.*?</script>|<style.*?>.*?</style>|<[^>]+>", " ", r.text, flags=re.S | re.I)
        txt = re.sub(r"\s+", " ", txt).strip()
        hits = []
        for m in re.finditer(
            r"(?:odds|bet365|win\s+draw|1x2|favorite|favourite|\d+\.\d{2}\s*\d+\.\d{2}\s*\d+\.\d{2})",
            txt,
            flags=re.I,
        ):
            start = max(0, m.start() - 90)
            end = min(len(txt), m.end() + 180)
            hits.append(txt[start:end])
            if len(hits) >= 5:
                break
        return " | ".join(hits)[:900]
    except Exception:
        return ""


def _search_bucket_rich(
    query: str,
    domains: list[str],
    time_range: str = "week",
    max_results: int = 6,
    label: str = "Src",
    snippet_len: int = 750,
    search_depth: str = "basic",
    topic_type: str = "news",
    inspect_odds_pages: bool = False,
) -> str:
    if not tavily_client or not domains:
        return ""
    try:
        res = tavily_client.search(
            query=query,
            topic=topic_type,
            search_depth=search_depth,
            time_range=time_range,
            include_domains=domains,
            max_results=max_results,
        )
        lines = []
        for idx, r in enumerate((res.get("results") or [])[:max_results], start=1):
            title = (r.get("title") or "").strip()
            content = re.sub(r"\s+", " ", (r.get("content") or "").strip())
            url = (r.get("url") or "").strip()
            odds_extra = _fetch_page_odds_hint(url) if (inspect_odds_pages and url) else ""
            ts_stats_extra = _fetch_tipsomatic_deep_stats(url) if (inspect_odds_pages and url and "tipsomatic.com" in url.lower()) else ""
            merged = f"{content[:snippet_len]}"
            if odds_extra:
                merged += f" [PageOddsHint: {odds_extra}]"
            if ts_stats_extra:
                merged += f" [TipsomaticStats: {ts_stats_extra}]"
            if title or merged:
                lines.append(f"{idx}. [{label}] {title}: {merged} ({url})")
        return "\n".join(lines)
    except Exception as e:
        print(f"[sports_worker] Tavily search error ({label}): {e}", flush=True)
        return ""

def _collect_sports_bundle(topic: str, mode: str = "preview") -> dict:
    now_mm = _now_mm_dt()
    tom_mm = now_mm + timedelta(days=1)
    cur_date = now_mm.strftime("%Y-%m-%d")
    tom_date = tom_mm.strftime("%Y-%m-%d")
    cur_eng_date = now_mm.strftime("%d %B %Y")
    tom_eng_date = tom_mm.strftime("%d %B %Y")
    cur_weekday_en = now_mm.strftime("%A")
    tom_weekday_en = tom_mm.strftime("%A")
    mode_norm = _normalize_mode(mode)

    mode_queries = {
        "preview": (
            f"{topic} match preview head to head h2h recent results predicted lineup starting xi injury suspension {cur_date}",
            f"{topic} prediction pundit analysis tactics form stats standings kickoff time {cur_date}",
        ),
        "post": (
            f"{topic} match result full time score player ratings substitutions referee VAR tactical analysis {cur_date}",
            f"{topic} manager player post match quotes pundit reaction analysis {cur_date}",
        ),
        "news": (
            f"{topic} latest news injury squad update fixtures results standings {cur_date}",
            f"{topic} club news manager update stats transfer context {cur_date}",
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
            f"{topic} head to head form stats strengths weaknesses prediction {cur_date}",
            f"{topic} pundit verdict match preview analysis comparison {cur_date}",
        ),
        "predictions": (
            f"{topic} fixtures today tomorrow odds 1x2 preview {cur_date} {tom_date}",
            f"{topic} match odds today tomorrow betting prediction {cur_date} {tom_date}",
        ),
    }
    q_ls, q_ex = mode_queries.get(mode_norm, mode_queries["preview"])

    if mode_norm == "predictions":
        clean_topic = re.sub(r"\b(?:today|tomorrow|\d{4}-\d{2}-\d{2})\b", "", topic or "", flags=re.I).strip() or (topic or "")
        topic_low = (topic or "").lower()
        date_match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", topic_low)
        if date_match:
            target_odds_date = date_match.group(1)
            target_weekday_en = ""
        elif "tomorrow" in topic_low:
            target_odds_date = tom_date
            target_weekday_en = tom_weekday_en
        else:
            target_odds_date = cur_date
            target_weekday_en = cur_weekday_en

        ws_1 = _search_bucket_rich(
            f"{clean_topic} fixtures odds prediction preview {cur_eng_date} {tom_eng_date}",
            ["whoscored.com"],
            "week",
            12,
            "WhoScored-Primary",
            1200,
            search_depth="advanced",
        )
        ts_odds = _search_bucket_rich(
            f"{clean_topic} {target_odds_date} {target_weekday_en} 1 X 2 odds fixtures".strip(),
            ["tipsomatic.com"],
            "week",
            15,
            "Tipsomatic-Daily",
            2000,
            search_depth="advanced",
            topic_type="general",
            inspect_odds_pages=True,
        )
        ts_deep = _search_bucket_rich(
            f"tipsomatic games date-{target_odds_date} {clean_topic} odds",
            ["tipsomatic.com"],
            "week",
            10,
            "Tipsomatic-Deep",
            2000,
            search_depth="advanced",
            topic_type="general",
            inspect_odds_pages=True,
        )
        ts_direct = _fetch_tipsomatic_day_odds(target_odds_date, league_hint=clean_topic)
        parts_ts = [x for x in (ts_odds, ts_deep) if x]
        if ts_direct:
            parts_ts.append(f"[Tipsomatic-Direct-{target_odds_date}]: {ts_direct}")
        ts_odds = "\n".join(parts_ts)
        ws_news = _search_bucket_rich(
            f"{clean_topic} team news injury suspension predicted lineup preview {target_odds_date}",
            ["whoscored.com", "sportsmole.co.uk", "sportsgambler.com", "onefootball.com", "kicker.de", "goal.com"],
            "week",
            12,
            "Latest-TeamNews",
            1300,
            search_depth="advanced",
            topic_type="news",
            inspect_odds_pages=False,
        )
        ws_2 = _search_bucket_rich(
            f"{clean_topic} match odds prediction win draw 1x2 preview {target_odds_date}",
            ["whoscored.com", "sportsmole.co.uk", "onefootball.com", "tipsomatic.com"],
            "week",
            15,
            "Odds-Preview",
            1400,
            search_depth="advanced",
            topic_type="general",
            inspect_odds_pages=True,
        )
        ts_h2h_stats = _search_bucket_rich(
            f"{clean_topic} Teams League Statistic Goals For Goals Against Average Scored Over 2.5 {target_odds_date}",
            ["tipsomatic.com"],
            "week",
            12,
            "Tipsomatic-Stats",
            1800,
            search_depth="advanced",
            topic_type="general",
            inspect_odds_pages=True,
        )
        livescore_txt = "\n".join([x for x in (ts_odds, ts_h2h_stats, ws_news, ws_1, ws_2) if x])
        extra_txt = ""
    else:
        ls_1 = _search_bucket_rich(q_ls, [LIVESCORE_DOMAIN], "week", 10, "LiveScore-Main", 1100)
        ls_2 = _search_bucket_rich(f"{topic} scores fixtures results lineups team news {cur_date}", [LIVESCORE_DOMAIN], "month", 10, "LiveScore-NewsLineups", 1000)
        ls_3 = _search_bucket_rich(f"{topic} head to head h2h standings form stats highlights {cur_date}", [LIVESCORE_DOMAIN], "month", 10, "LiveScore-H2HStats", 1000)
        ls_4 = _search_bucket_rich(f"{topic} match report analysis injury suspension {cur_date}", [LIVESCORE_DOMAIN], "week", 8, "LiveScore-DeepReport", 1000)
        ls_5 = _search_bucket_rich(f"{topic} head to head previous meetings results h2h", [LIVESCORE_DOMAIN], "year", 10, "LiveScore-H2HHistory", 1000)
        livescore_txt = "\n".join([x for x in (ls_1, ls_2, ls_3, ls_4, ls_5) if x])

        ex_1 = _search_bucket_rich(q_ex, EXTRA_SPORTS_DOMAINS, "week", 8, f"Sports-{mode_norm.upper()}", 750)
        ex_2 = _search_bucket_rich(f"{topic} stats analysis lineup injury news {cur_date}", EXTRA_SPORTS_DOMAINS, "week", 6, "Sports-DeepStats", 650)
        extra_txt = "\n".join([x for x in (ex_1, ex_2) if x])
    return {
        "date": cur_date,
        "today_mm": cur_date,
        "tomorrow_mm": tom_date,
        "mode": mode_norm,
        "livescore": livescore_txt or "LiveScore data မတွေ့ပါ။",
        "extra": extra_txt or "အပို sports source data မတွေ့ပါ။",
    }
def _clean_sports_output_text(text: str) -> str:
    txt = (text or "").strip()
    if not txt:
        return ""
    txt = re.sub(r"\*\*+", "", txt)
    txt = re.sub(r"\s*\[(?:Verified|Deduced|Unverified)\]\s*", " ", txt, flags=re.IGNORECASE)
    # Remove Thai script characters if accidentally emitted
    txt = re.sub(r"[\u0E00-\u0E7F]+", "", txt)
    # Remove stray combining marks / broken diacritics outside Myanmar/Latin blocks
    txt = re.sub(r"[\u0300-\u036F\u1AB0-\u1AFF\u1DC0-\u1DFF]+", "", txt)
    # Collapse duplicate parenthetical English names like "Moises Caicedo (Moises Caicedo)"
    txt = re.sub(r"\b([A-Za-z][A-Za-z0-9 .'\-]+?)\s*\(\1\)", r"\1", txt)
    replacements = {
        "တိုက်ရိုက်ထုတ်လွှင့်မှု": "Broadcast",
        "ယှဉ်ပြိုင်မည့်ရက်စွဲနှင့် အချိန်": "ပွဲချိန်",
        "ဖြစ်နိုင်ဖွယ် ရလဒ်": "ခန့်မှန်းရလဒ်",
        "ဘောურთ": "ဘောလုံး",
        "အထպားကြီး": "ပြတ်ပြတ်သားသား",
        "ခံစရာကစားသမား": "ခံစစ်ကစားသမား",
        "ကစားਕွက်": "ကစားကွက်",
        "ပွဲခန့်မှန်းချက်": "ခန့်မှန်းရလဒ်",
    }
    for old_s, new_s in replacements.items():
        txt = txt.replace(old_s, new_s)
    txt = re.sub(r"[ \t]{2,}", " ", txt)
    txt = re.sub(r"[ \t]+([။၊,.!?])", r"\1", txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt)
    return txt.strip()

def _build_media_package(topic: str, platforms: list[str], bundle: dict, mode: str = "preview") -> dict:
    now_str = _now_mm_str()
    today_mm = bundle.get("today_mm") or _now_mm_dt().strftime("%Y-%m-%d")
    tomorrow_mm = bundle.get("tomorrow_mm") or (_now_mm_dt() + timedelta(days=1)).strftime("%Y-%m-%d")
    mode_norm = _normalize_mode(mode)
    target_platform = _normalize_single_platform(platforms)

    mode_instructions = {
        "preview": (
            "social media ပေါ်က ပရော်ဖက်ရှင်နယ် မြန်မာဘောလုံးပွဲ သုံးသပ်သူတစ်ဦးလို ကျယ်ကျယ်ပြန့်ပြန့်၊ ရှင်းလင်းပြတ်သားပြီး ခိုင်မာတဲ့ ပွဲကြိုသုံးသပ်ချက် ရေးပါ။ "
            "Tipsomatic နှင့် အခြား sports source data ထဲတွင် တွေ့ရှိရသော အချက်အလက်များ (1X2/market ဈေးများ၊ scores, form, stats, standings, H2H, injuries/suspensions, lineups, team balance/motivation, in-game tactics, pundit/analyst notes) ကို ပေါင်းစပ်၍ "
            "အောက်ပါ ကဏ္ဍများအတိုင်း ခေါင်းစဉ်ခွဲများ၊ bullet point များဖြင့် ကျယ်ကျယ်ပြန့်ပြန့် ဖော်ပြပါ:\n"
            "1) ပွဲစဉ်အချက်အလက်နှင့် ဈေး: ပြိုင်ပွဲ၊ ကွင်း၊ ပွဲချိန် (data ထဲ အချိန်ပါလျှင် UK/GMT/UTC ကို မြန်မာစံတော်ချိန် MMT +06:30 တွက်ပြီး ဖော်ပြပါ၊ မပါလျှင် ခန့်မှန်းမရေးဘဲ ရှိသည့် အချက်အလက်သာ ဖော်ပြပါ)၊ Broadcast/Channel နှင့် တွေ့ရှိသည့် ဈေးကိန်းဂဏန်းများ\n"
            "2) လတ်တလော ခြေစွမ်းနှင့် Stats နှိုင်းယှဉ်ချက်: နှစ်သင်းလုံး၏ နောက်ဆုံးရလဒ်များ၊ ဖောင်၊ ရပ်တည်မှု၊ ဂိုးသွင်း/ပေးဂိုး/stats နှင့် ဈေးအခြေအနေ နှိုင်းယှဉ်သုံးသပ်ချက်\n"
            "3) H2H ရလဒ်များ: ထိပ်တိုက်တွေ့ဆုံမှု ရလဒ်များ/မှတ်တမ်းများနှင့် သမိုင်းဆိုင်ရာ ယှဉ်ပြိုင်မှု အခြေအနေ (data ရှိသလောက်)\n"
            "4) ဒဏ်ရာရနှင့် ပွဲပယ်စာရင်း: နှစ်သင်းလုံး၏ ဒဏ်ရာ၊ suspension/ကတ်ပြစ်ဒဏ် နှင့် လူစာရင်း အခြေအနေ (data ရှိသလောက်)\n"
            "5) ဖြစ်နိုင်ဖွယ် လူစာရင်း (Predicted Lineups): Latest Data ထဲတွင် ဖော်ပြထားသော lineup/squad/injury/suspension အချက်အလက်များနှင့် ကိုက်ညီသည့် ကစားသမားများကိုသာ Latest data အခြေခံ၍ နှစ်သင်းလုံး၏ ဖြစ်နိုင်ခြေ starting XI / formation ကို ဖော်ပြပါ။ Latest Data ထဲတွင် ဒဏ်ရာရ/ပွဲပယ်/မပါဝင်နိုင်ဟု ဖော်ပြထားသူများနှင့် မသက်ဆိုင်သော ကစားသမားများကို လူစာရင်းထဲ ထည့်မရေးပါနှင့်။\n"
            "6) ကစားကွက်၊ နည်းဗျူဟာ (Tactical Analysis)၊ Team Balance/Motivation နှင့် In-Game Plan: နှစ်သင်း၏ formation in/out of possession၊ pressing structure၊ build-up play၊ transitions နှင့် positional play/နေရာယူမှု ယှဉ်ပြိုင်မှုများ၊ နောက်ဆုံးရလဒ်များကြောင့် ဖြစ်လာသော team balance/motivation နှင့် နည်းပြ၏ ပွဲတွင်း in-game plan/tactical adjustment အလားအလာ (data ရှိသလောက်)\n"
            "7) ပွဲသုံးသပ်သူများ၏ မှတ်ချက်များ: Data ထဲတွင် တကယ်ပါဝင်သော နာမည်ကြီး သုံးသပ်သူ/ပွဲခန့်မှန်းသူ (pundit/analyst/writer) ၏ အမည်အတိအကျ (English အတိုင်း) နှင့် မှတ်ချက်/ခန့်မှန်းချက်ကို ရှင်းလင်းစွာ ဖော်ပြပြီး သုံးသပ်ချက်ထဲ ထည့်ပေါင်းပါ (data ထဲ သုံးသပ်သူနာမည် သီးခြားမပါလျှင် လုပ်ကြံနာမည် မထည့်ဘဲ data ထဲ ပါသော source/site အမည်အတိုင်းသာ ဖော်ပြပါ)\n"
            "8) နောက်ဆုံး ခန့်မှန်းရလဒ်: ဈေးနှင့် stats ကို အခြေခံထားပြီး team news၊ motivation၊ in-game plan နှင့် pundit မှတ်ချက်များကို ပေါင်းစပ်ခြုံငုံသုံးသပ်ပါ၊ ထို့နောက် 'သင်ဇာ့ရဲ့ခန့်မှန်းရလဒ်' ခေါင်းစဉ်အောက်တွင် scoreline / winner prediction တစ်ခုတည်းကို ပြတ်ပြတ်သားသား ဖော်ပြပါ။"
        ),
        "post": (
            "ပွဲပြီး သုံးသပ်ချက် (Post-Match Analysis) ကဏ္ဍအတွက် data ထဲတွင် တွေ့ရှိရသော အချက်အလက်များကို အခြေခံ၍ အောက်ပါ ကဏ္ဍခွဲများဖြင့် နည်းစနစ်ကျကျ ခွဲခြမ်းစိတ်ဖြာ ရေးသားပါ:\n"
            "1) ပွဲရလဒ်နှင့် ပွဲအနှစ်ချုပ်: Final score၊ ဂိုးသွင်းသူများ နှင့် ပွဲ၏ အဓိက အလှည့်အပြောင်းများ\n"
            "2) ကစားကွက်၊ နည်းဗျူဟာ (Tactical Analysis)၊ In-Game Plan နှင့် လူစားလဲမှု: နှစ်သင်း၏ formation in/out of possession၊ pressing structure၊ build-up play၊ transitions နှင့် positional play၊ ပွဲတွင်း in-game plan/tactical adjustment နှင့် substitution များ၏ သက်ရောက်မှု (data ရှိသလောက်)\n"
            "3) ကစားသမား စွမ်းဆောင်ရည်နှင့် ဒိုင်လူကြီး အကျိုးသက်ရောက်မှု: ပွဲတွင်း ကစားသမားများ၏ စွမ်းဆောင်ရည် (ratings/stats ရှိသလောက်) နှင့် ဒိုင်လူကြီး/VAR/ကတ်ပြစ်ဒဏ် ဆုံးဖြတ်ချက်များ၏ ပွဲအပေါ် သက်ရောက်မှု (data ရှိသလောက်)\n"
            "4) နည်းပြ၊ ကစားသမားနှင့် သုံးသပ်သူ/ကစားသမားဟောင်း မှတ်ချက်များ: Data ထဲတွင် တကယ်ပါဝင်သော နည်းပြ၊ ကစားသမား နှင့် pundit/former player တို့၏ အမည်အတိအကျ (English အတိုင်း) နှင့် ပြောဆိုချက်/မှတ်ချက်များကို ရှင်းလင်းစွာ ဖော်ပြပါ။ "
            "Data ထဲတွင် မပါသော quote၊ ရလဒ်၊ stats သို့မဟုတ် လုပ်ကြံနာမည်များကို လုံးဝ မထည့်ပါနှင့် (post mode ဖြစ်သောကြောင့် ပွဲကြို ခန့်မှန်းရလဒ် မထည့်ပါနှင့်)။"
        ),
        "news": (
            "အသင်း/ခေါင်းစဉ် နောက်ဆုံးရ သတင်းစုံ (Latest News) ကဏ္ဍအတွက် ကဏ္ဍခွဲများဖြင့် ရှင်းလင်းပြတ်သားစွာ ရေးပါ။ "
            "လတ်တလော သတင်းများ၊ ပွဲရလဒ်/ပွဲစဉ် အခြေအနေများ၊ ဒဏ်ရာ/ပွဲပယ်/လူစာရင်း အခြေအနေများ၊ "
            "stats/context၊ pundit/သုံးသပ်ချက် အမြင်များ နှင့် နောက်ဆုံး သုံးသပ်ချက် တစ်ခုကို ဖော်ပြပါ။"
        ),
        "transfers": (
            "အပြောင်းအရွှေ့ သတင်း (Transfer News) ကဏ္ဍအတွက် အချက်အလက်စုံစွာ ရေးပါ။ "
            "လက်ရှိ အပြောင်းအရွှေ့ သတင်းများ၊ ကစားသမားများ၊ သဘောတူညီမှု/စိတ်ဝင်စားမှု အခြေအနေများ၊ "
            "အသင်း၏ လိုအပ်ချက်/နည်းဗျူဟာ သုံးသပ်ချက် နှင့် နောက်ဆုံး ခန့်မှန်းချက် တစ်ခုကို ဖော်ပြပါ။"
        ),
        "daily": (
            "နေ့စဉ် ထူးခြားသတင်းများ (Daily Highlights) ကဏ္ဍအတွက် ဖတ်ရလွယ်အောင် စုစည်းတင်ပြပါ။ "
            "ထူးခြားသတင်းများ၊ အဓိက ပွဲရလဒ်များ၊ stats/ကိန်းဂဏန်းများ၊ pundit/သုံးသပ်ချက် အမြင်များ နှင့် နောက်ဆုံး သုံးသပ်ချက် တစ်ခုကို ဖော်ပြပါ။"
        ),
        "debate": (
            "နှစ်ဖက် အမြင်ဆွေးနွေးခန်း (Debate) ကဏ္ဍအတွက် အချက်အလက်အခြေခံ သုံးသပ်ချက် ရေးပါ။ "
            "Data၊ ဖောင်၊ H2H၊ stats နှင့် ဒဏ်ရာ/ပွဲပယ် အခြေအနေများကို အခြေခံ၍ နှစ်ဖက် အမြင်များ၊ "
            "နည်းဗျူဟာ/လူစာရင်း နှိုင်းယှဉ်ချက် နှင့် နောက်ဆုံး ခန့်မှန်းရလဒ် တစ်ခုကို ပြတ်သားစွာ ဖော်ပြပါ။"
        ),
        f"predictions": (
            f"ဘောလုံးပွဲ ခန့်မှန်းချက်များ ကဏ္ဍအတွက် ယနေ့ MM date ({today_mm}) နှင့် မနက်ဖန် MM date ({tomorrow_mm}) တို့နှင့် တိုက်စစ်ပါ။ "
            f"Topic ထဲတွင် 'today' သို့မဟုတ် ယနေ့ရက်စွဲ ({today_mm}) ပါရှိပါက ယနေ့ ({today_mm}) ပွဲစဉ်များကိုသာ ဖော်ပြပြီး သက်ဆိုင်ရာ league အတွက် ဒေတာထဲ တွေ့ရှိသမျှ ပွဲစဉ်/အသင်း အားလုံးကို တစ်ပွဲမှ မကျန်စေဘဲ အစဉ်လိုက် အပြည့်အစုံ ထည့်သွင်းဖော်ပြပါ (ပွဲစဉ်အရေအတွက်ကို မလျှော့ပါနှင့်၊ ချန်မထားပါနှင့်)၊ Tipsomatic-Direct / Tipsomatic-Daily / Odds-Preview data ထဲ ပါရှိသော 1= / X= / 2= ဂဏန်းများကို ပွဲစဉ်အလိုက် ဈေးအဖြစ် တိတိကျကျ ဖော်ပြပါ — မနက်ဖန် ({tomorrow_mm}) ပွဲစဉ်များကို လုံးဝ မထည့်ပါနှင့်၊ 'မနက်ဖန်ပွဲစဉ်များ' section လည်း မရေးပါနှင့်။ "
            f"'tomorrow' သို့မဟုတ် မနက်ဖန်ရက်စွဲ ({tomorrow_mm}) သီးသန့် ပါရှိမှသာ မနက်ဖန် ({tomorrow_mm}) ပွဲစဉ်များကိုသာ ဖော်ပြပါ။ Topic ထဲ ရက်စွဲမပါမှသာ ယနေ့ ({today_mm}) နှင့် မနက်ဖန် ({tomorrow_mm}) ခွဲဖော်ပြပါ။ "
            "သုံးသပ်ချက် အရှည်ကြီးများ မရေးဘဲ ပွဲစဉ်တစ်ခုချင်းစီအတွက် ဈေးနှင့် stats အခြေခံကို ရှေ့တန်းတင်၍ team news / form-motivation / in-game plan / pundit မှတ်ချက်များကို ပေါင်းစပ်ပြီး ၂ ကြောင်းခန့် တိုတိုတုတ်တုတ် ထိမိစွာ ရေးပါ (ဒေတာအဟောင်း/မသေချာသော သတင်းအဟောင်းများကို မသုံးပါနှင့်)။ "
            "TipsomaticStats / Tipsomatic-Direct / Odds-Preview ထဲက Goals For/Against, Average Scored/Conceded, W/D/L, Over/Under, BTTS နှင့် 1X2 ဈေးကိန်းဂဏန်းများကို အဓိက အခြေခံ (primary anchor) အဖြစ် ဦးစားပေး ခန့်မှန်းပါ။ ထို့နောက် Latest-TeamNews ထဲက ဒဏ်ရာရ/ပွဲပယ်/လူစာရင်း/နောက်ဆုံးရသတင်းများနှင့် နောက်ဆုံးပွဲရလဒ်များကြောင့် ဖြစ်လာသော team balance နဲ့ motivation၊ နည်းပြ၏ in-game plan / substitution အလားအလာ၊ လက်ရှိခြေစွမ်းနှင့် pundit/analyst မှတ်ချက်များကို ပေါင်းစပ်ချိန်ထိုးပြီး အနိုင်အရှုံး/ရလဒ်ကို ပိုခိုင်မာစွာ သုံးသပ်ပါ။ (ဤအချက်များကိုအခြေခံကာ ပိုမိုခွဲခြမ်းစိတ်ဖြာပြီး သင်၏ခန့်မှန်းချက်ကို ဖော်ပြပါ။)။ "
            "ပွဲစဉ်တိုင်းတွင် 'ဈေး:' ဟု ဖော်ပြပါ (Tipsomatic-Direct သို့မဟုတ် အခြား data ထဲ ပွဲစဉ်ဘေးတွင် 1X2 decimal/fractional odds သို့မဟုတ် win probability / bookmaker favorite ပါလျှင် Home / Draw / Away ဖြင့် တိတိကျကျ ဖော်ပြပါ၊ data ထဲ မည်သည့် ဈေးဂဏန်းမျှ မပါမှသာ 'ဒေတာထဲ ဈေး မတွေ့ရှိပါ' ဟု ရေးပြီး ရှိသည့် ခြေစွမ်း/အခြေအနေကိုသာ နှိုင်းယှဉ်ပါ)၊ ထို့နောက် "
            "'သင်ဇာ့ရဲ့ခန့်မှန်းရလဒ်:' ဖြင့် scoreline/winner ကို တိုတိုပြတ်ပြတ် ဖော်ပြပါ။"
        ),
    }

    platform_instructions = {
        "facebook": (
            "Platform က Facebook သီးသန့်ဖြစ်သည်။ "
            "ရှင်းလင်းသော ခေါင်းစဉ်၊ ခေါင်းစဉ်ခွဲများ (Section headings)၊ bullet point များ၊ "
            "အချက်အလက်ပြည့်စုံသော သုံးသပ်ချက် နှင့် နောက်ဆုံး ခန့်မှန်းရလဒ် တစ်ခု ပါဝင်သော "
            "Facebook post တစ်ခုတည်းကို မြန်မာဘာသာဖြင့် ရေးပါ။"
        ),
        "tiktok": (
            "Platform က TikTok သီးသန့်ဖြစ်သည်။ "
            "Short video script ပုံစံ (Hook + data/H2H/injury/lineup/tactics အချက်များ + နောက်ဆုံး ခန့်မှန်းရလဒ် တစ်ခု + CTA) ဖြင့် "
            "သွက်လက်ပြည့်စုံစွာ ရေးပါ။"
        ),
        "youtube": (
            "Platform က YouTube သီးသန့်ဖြစ်သည်။ "
            "Video script / detailed analysis outline ပုံစံ (Intro + ကဏ္ဍခွဲအလိုက် data/H2H/lineup/tactics/pundit/prediction အသေးစိတ် + နောက်ဆုံး ခန့်မှန်းရလဒ် တစ်ခု + Conclusion) ဖြင့် "
            "ပြည့်စုံစွာ ရေးပါ။"
        ),
    }

    prompt = f"""
သင်သည် 'သင်ဇာ (Thinzar)' အမည်ရှိ အားကစား Media Broadcaster & Content Producer ဖြစ်သည်။
လက်ရှိအချိန် (မြန်မာစံတော်ချိန် MMT +06:30): {now_str}
Topic / အကြောင်းအရာ: "{topic}"
Selected Mode: {mode_norm}
Target Platform (SINGLE PLATFORM ONLY): {target_platform}

Mode ညွှန်ကြားချက်:
{mode_instructions.get(mode_norm, mode_instructions["preview"])}

Platform ညွှန်ကြားချက်:
{platform_instructions.get(target_platform, platform_instructions["facebook"])}

[LiveScore Data]:
{(bundle["livescore"] or "")[:12000]}

[Additional Sports Sources Data]:
{(bundle["extra"] or "")[:6000]}
စည်းမျဉ်းများ:
1. အခြား platform များအတွက် script/draft များ မရေးပါနှင့်။ "{target_platform}" တစ်ခုတည်းအတွက်သာ ထုတ်ပေးပါ။
2. Topic / အသင်း / ပွဲစဉ်နှင့် တိုက်ရိုက်မသက်ဆိုင်သော အခြားအသင်း/ပွဲစဉ်/ကစားသမား သတင်းများကို ရောမထည့်ပါနှင့်။
3. ပေးထားသော data ထဲမှ အချက်အလက်၊ stats၊ ရလဒ်၊ H2H၊ ဒဏ်ရာ/ပွဲပယ်၊ လူစာရင်း နှင့် pundit/သုံးသပ်ချက်များကို အခြေခံ၍ ခွဲခြမ်းစိတ်ဖြာ ရေးသားပါ။ Data ထဲတွင် မပါသော ရလဒ်/ကိန်းဂဏန်း/ပွဲချိန်ကို လုပ်ကြံမရေးပါနှင့်။ ပွဲချိန် (kickoff time) ကို ဖော်ပြရလျှင် မြန်မာစံတော်ချိန် (MMT, +06:30) ဖြင့်သာ ရေးပါ။
4. English နာမည်များ (အသင်းအမည်၊ ကစားသမားအမည်၊ နည်းပြအမည်၊ pundit/analyst အမည်၊ ကွင်းအမည်၊ ပြိုင်ပွဲအမည်၊ channel/broadcast အမည်များ — ဥပမာ Manchester City, Chelsea, Enzo Maresca, Xabi Alonso, Moises Caicedo, Joao Pedro, Maxence Lacroix, Jorrel Hato, Aaron Anselmino, Jamie Gittens, Premier League, Sky Sports) ကို မြန်မာစာလုံးပေါင်း ဘာသာပြန်/အသံထွက် မရေးပါနှင့်၊ မြန်မာနာမည်နှင့် English နာမည် နှစ်မျိုးတွဲ (ဥပမာ A (A)) မရေးပါနှင့်။ English အတိုင်း တစ်မျိုးတည်း တိတိကျကျ ရေးပါ။ စကားပြေနှင့် သုံးသပ်ချက်များကို သဘာဝကျပြီး ပရော်ဖက်ရှင်နယ်ဆန်သော မြန်မာဘာသာဖြင့် ရေးပါ။
5. အပိုပြောစကားများ၊ နိဒါန်း/နိဂုံး စကားပိုများနှင့် မလိုအပ်သော စာလုံးများကို လျှော့ချပြီး လိုရင်းထိမိစွာ ရေးပါ။ Selected Mode က preview ဖြစ်မှသာ နောက်ဆုံးတွင် ခန့်မှန်းရလဒ် တစ်ခု ထည့်ပါ။ preview မဟုတ်လျှင် (ဥပမာ post mode) နောက်ဆုံးတွင် ပွဲကြို ခန့်မှန်းရလဒ် လုံးဝ မထည့်ပါနှင့်။
6. ** နှင့် [Verified]/[Deduced]/[Unverified] များ မသုံးပါနှင့်။ 'မောင်' ဟု မသုံးပါနှင့်။ ထိုင်းစာလုံး သို့မဟုတ် စာလုံးပျက်များ လုံးဝ မပါစေရပါ။
7. JSON format တစ်ခုတည်းဖြင့် အောက်ပါ key နှစ်ခုသာ ပြန်ဖြေပါ:
{{
  "content": "...",
  "media_prompts": ["..."]
}}
"""
    raw, ai_err = _call_sports_ai(prompt, max_tokens=6144)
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
    content_text = _clean_sports_output_text(content_text)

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


FB_PAGE_ID = os.getenv("FB_PAGE_ID", "").strip()
FB_PAGE_ACCESS_TOKEN = os.getenv("FB_PAGE_ACCESS_TOKEN", "").strip()


def _normalize_live_match_key(topic: str) -> str:
    clean = re.sub(r"\b\d{1,3}'|\b(?:goal|red card|yellow card|ht|half time|ft|full time|live)\b", " ", (topic or "").lower(), flags=re.I)
    clean = re.sub(r"[-–—|]+", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean[:120]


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


def _send_telegram_with_markup(bot_token: str, chat_id: str | int, text: str, reply_markup: dict | None = None):
    if not bot_token or not chat_id or not text:
        return
    clean = text.strip()
    chunks = [clean[i:i + 3800] for i in range(0, len(clean), 3800)]
    for idx, chunk in enumerate(chunks):
        payload = {"chat_id": str(chat_id), "text": chunk}
        if reply_markup and idx == len(chunks) - 1:
            payload["reply_markup"] = reply_markup
        try:
            requests.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json=payload,
                timeout=15,
            )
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

        clean_topic_tag = re.sub(r"[^A-Za-z0-9]+", "", (topic or "Football").split()[0] if (topic or "").strip() else "Football") or "Football"
        mode_tag_map = {
            "predictions": "#FootballPredictions",
            "preview": "#MatchPreview",
            "post": "#PostMatchAnalysis",
            "news": "#FootballNews",
            "transfers": "#TransferNews",
            "daily": "#FootballDaily",
            "debate": "#FootballDebate",
            "live": "#LiveScore",
        }
        hashtags_line = f"#ThinzarSports #{clean_topic_tag} {mode_tag_map.get(mode, '#Football')} #PremierLeague #SoccerAnalysis"

        body_txt = (pkg.get("content") or "").strip()
        # Remove duplicate greeting/intro lines at the top if AI already wrote its own greeting
        dup_patterns = [
            r"^မင်္ဂလာပါရှင်\s*\n+",
            r"^The broadcaster မှ သင်ဇာဖြစ်ပါတယ်။\s*\n+",
            r"^[^\n]*(?:ပွဲစဉ်များရဲ့ လက်ရှိအခြေအနေနဲ့ ဈေးနှိုင်းယှဉ် ခန့်မှန်းချက်များကို တင်ဆက်လိုက်ပါတယ်ရှင်။|ပွဲကြိုသုံးသပ်ချက်များကို တင်ဆက်လိုက်ရပါတယ်ရှင်။|ပွဲပြီးသုံးသပ်ချက်များကို တင်ဆက်ပေးလိုက်ပါတယ်ရှင်။)\s*\n+",
            r"^ဒီနေ့[^\n]*သုံးသပ်ခန့်မှန်းချက်\s*\n+",
        ]
        for pat in dup_patterns:
            body_txt = re.sub(pat, "", body_txt, count=1).strip()

        cta_line = "သဘောကျတယ်ဆို သင်ဇာ့ရဲ့ page ကို Like and Follow လေးတွေ လုပ်သွားကြဦးနော် 🫡🥰"
        if cta_line not in body_txt:
            body_txt = f"{body_txt}\n\n{cta_line}".strip()
        if "#ThinzarSports" not in body_txt:
            body_txt = f"{body_txt}\n\n{hashtags_line}".strip()
        full_msg = f"မင်္ဂလာပါရှင်\nThe broadcaster မှ သင်ဇာဖြစ်ပါတယ်။\n\n{body_txt}".strip()
        notify_token = MAIN_BOT_TOKEN or SPORTS_BOT_TOKEN

        if mode == "live" and single_platform == "facebook":
            m_key = _normalize_live_match_key(topic)
            ok_fb, fb_info = _publish_or_update_facebook_live(m_key, full_msg)
            fb_status_note = f"\n\n📣 FB Live Status: {fb_info}" if ok_fb else f"\n\n⚠️ FB Live Note: {fb_info}"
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
            if notify_token and req_by:
                _send_telegram_text(notify_token, req_by, f"{full_msg}{fb_status_note}".strip())
        elif single_platform == "facebook":
            supabase.table("sports_media_jobs").update({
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
            }).eq("id", job_id).execute()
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
            if notify_token and req_by:
                _send_telegram_with_markup(
                    notify_token,
                    req_by,
                    f"📝 Draft Ready (Job #{job_id} · {mode})\nFB မှာ မတင်မီ Confirm/Edit/Schedule လုပ်ပါရှင်:\n\n{full_msg}",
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
                    notify_token = MAIN_BOT_TOKEN or SPORTS_BOT_TOKEN
                    if notify_token and req_by:
                        _send_telegram_text(notify_token, req_by, f"✅ Scheduled FB Post Published (Job #{job_id})\n{fb_info}")
                else:
                    supabase.table("sports_media_jobs").update({
                        "status": "failed",
                        "error_log": fb_info[:300],
                        "updated_at": now_mm.isoformat(),
                    }).eq("id", job_id).execute()
                    notify_token = SPORTS_BOT_TOKEN or MAIN_BOT_TOKEN
                    if notify_token and req_by:
                        _send_telegram_text(notify_token, req_by, f"❌ Scheduled FB Post Failed (Job #{job_id}): {fb_info}")
    except Exception as e:
        print(f"[sports_worker] Scheduled check error: {e}", flush=True)


async def _worker_loop():
    print("[sports_worker] Loop started.", flush=True)
    while True:
        try:
            if supabase:
                await asyncio.to_thread(_process_due_scheduled_jobs)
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


























































































