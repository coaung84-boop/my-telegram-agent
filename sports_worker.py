import os
import re
import json
import time
import base64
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
THENEWSAPI_TOKEN = (
    os.getenv("THENEWSAPI_TOKEN", "").strip()
    or os.getenv("THE_NEWS_API_KEY", "").strip()
)

GEMINI_KEYS = [
    k.strip()
    for k in [
        os.getenv("SPORTS_GEMINI_API_KEY", ""),
        os.getenv("SPORTS_GEMINI_API_KEY_2", ""),
    ]
    if k and k.strip()
]
# Deduplicate while preserving order
GEMINI_KEYS = list(dict.fromkeys(GEMINI_KEYS))

GEMINI_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-4-hydrogen",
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
    deadline = time.monotonic() + 150.0
    capped_max_tokens = min(max(int(max_tokens or 5120), 5120), 6144)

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


def _normalize_odds_match_key(home_team: str, away_team: str) -> str:
    h = re.sub(r"[^a-z0-9]+", "_", (home_team or "").lower()).strip("_")
    a = re.sub(r"[^a-z0-9]+", "_", (away_team or "").lower()).strip("_")
    return f"{h}_vs_{a}".strip("_")


def _cache_prematch_odds(match_date: str, text_blob: str, competition: str = "", source: str = "tipsomatic") -> int:
    if not supabase or not match_date or not text_blob:
        return 0
    saved = 0
    now_iso = _now_mm_dt().isoformat()
    seen_keys = set()
    for line in text_blob.splitlines():
        ln = line.strip()
        if not ln:
            continue
        odds_matches = re.findall(r"\b(\d+\.\d{2})\b", ln)
        if len(odds_matches) < 3:
            continue
        o1, ox, o2 = odds_matches[0], odds_matches[1], odds_matches[2]
        head_part = re.split(r"\b\d+\.\d{2}\b", ln, maxsplit=1)[0]
        teams_m = re.search(r"([A-Za-z0-9 .'\-]{2,35}?)\s+(?:vs?\.?|[-–])\s+([A-Za-z0-9 .'\-]{2,35})", head_part, re.I)
        if teams_m:
            home_t = re.sub(r"^[\s•\-\*\|:0-9]+", "", teams_m.group(1)).strip()
            away_t = re.sub(r"\s+[\|\-:].*$", "", teams_m.group(2)).strip()
            m_key = _normalize_odds_match_key(home_t, away_t)
        else:
            home_t, away_t = "", ""
            m_key = re.sub(r"[^a-z0-9]+", "_", ln[:60].lower()).strip("_")
        if not m_key or m_key in seen_keys:
            continue
        seen_keys.add(m_key)
        row = {
            "match_date": match_date,
            "match_key": m_key[:120],
            "competition": (competition or "")[:120],
            "home_team": home_t[:80],
            "away_team": away_t[:80],
            "odds_1": o1,
            "odds_x": ox,
            "odds_2": o2,
            "raw_odds_text": f"{home_t} vs {away_t}: {o1} / {ox} / {o2}".strip(": ")[:240],
            "source": source,
            "updated_at": now_iso,
        }
        try:
            supabase.table("sports_prematch_odds").upsert(row, on_conflict="match_date,match_key").execute()
            saved += 1
        except Exception:
            pass
    return saved


def _load_cached_prematch_odds(match_dates: list[str], limit: int = 30) -> str:
    if not supabase or not match_dates:
        return ""
    lines = []
    for d in match_dates:
        if not d:
            continue
        try:
            res = (
                supabase.table("sports_prematch_odds")
                .select("match_date, competition, home_team, away_team, odds_1, odds_x, odds_2, raw_odds_text")
                .eq("match_date", d)
                .limit(limit)
                .execute()
            )
            for r in (res.data or []):
                txt = (r.get("raw_odds_text") or "").strip()
                if not txt:
                    h = (r.get("home_team") or "").strip()
                    a = (r.get("away_team") or "").strip()
                    o1, ox, o2 = r.get("odds_1") or "-", r.get("odds_x") or "-", r.get("odds_2") or "-"
                    txt = f"{h} vs {a}: {o1} / {ox} / {o2}"
                comp = (r.get("competition") or "").strip()
                prefix = f"[{d} | {comp}] " if comp else f"[{d}] "
                lines.append(f"{prefix}{txt}")
        except Exception:
            pass
    return "\n".join(lines)


def _collect_sports_bundle(topic: str, mode: str = "preview") -> dict:
    now_mm = _now_mm_dt()
    yest_mm = now_mm - timedelta(days=1)
    tom_mm = now_mm + timedelta(days=1)
    yest_date = yest_mm.strftime("%Y-%m-%d")
    cur_date = now_mm.strftime("%Y-%m-%d")
    tom_date = tom_mm.strftime("%Y-%m-%d")
    mode_norm = _normalize_mode(mode)

    mode_queries = {
        "preview": (
            f"{topic} match preview head to head h2h recent results predicted lineup starting xi injury suspension {cur_date}",
            f"{topic} prediction pundit analysis tactics form stats standings kickoff time {cur_date}",
        ),
        "post": (
            f"{topic} post match tactical analysis pundit reaction skysports tacticalfootballanalysis themastermindsite goal {cur_date}",
            f"{topic} manager player post match quotes tactics pressing half space transition analysis {cur_date}",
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
        "live": (
            f"{topic} live score goals red card yellow card half time full time {cur_date}",
            f"{topic} live commentary match tracker updates {cur_date}",
        ),
        "breaking": (
            f"{topic} breaking news official transfer injury manager sacked deal {cur_date}",
            f"{topic} latest football breaking updates announcement {cur_date}",
        ),
        "results_odds": (
            f"{topic} full time results scorers assists red card {yest_date} {cur_date}",
            f"{topic} match results goals red card 1x2 odds {yest_date} {cur_date}",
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

        mm_search_dates = " ".join(dict.fromkeys([cur_date, target_odds_date, tom_date]))
        ws_1 = _search_bucket_rich(
            f"{clean_topic} fixtures odds prediction preview {cur_date} {cur_eng_date} {tom_date} {tom_eng_date}",
            ["whoscored.com"],
            "week",
            12,
            "WhoScored-Primary",
            1200,
            search_depth="advanced",
        )
        ts_odds = _search_bucket_rich(
            f"{clean_topic} {cur_date} {target_odds_date} {target_weekday_en} 1 X 2 odds fixtures".strip(),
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
            f"tipsomatic games date-{target_odds_date} date-{cur_date} {clean_topic} odds",
            ["tipsomatic.com"],
            "week",
            10,
            "Tipsomatic-Deep",
            2000,
            search_depth="advanced",
            topic_type="general",
            inspect_odds_pages=True,
        )
        ts_direct_cur = _fetch_tipsomatic_day_odds(cur_date, league_hint=clean_topic)
        ts_direct_tgt = _fetch_tipsomatic_day_odds(target_odds_date, league_hint=clean_topic) if target_odds_date != cur_date else ""
        parts_ts = [x for x in (ts_odds, ts_deep) if x]
        if ts_direct_cur:
            parts_ts.append(f"[Tipsomatic-Direct-MM-{cur_date}]: {ts_direct_cur}")
        if ts_direct_tgt:
            parts_ts.append(f"[Tipsomatic-Direct-Target-{target_odds_date}]: {ts_direct_tgt}")
        ts_odds = "\n".join(parts_ts)
        ws_news = _search_bucket_rich(
            f"{clean_topic} team news injury suspension predicted lineup preview {mm_search_dates}",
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
            f"{clean_topic} match odds prediction win draw 1x2 preview {mm_search_dates}",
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
            f"{clean_topic} Teams League Statistic Goals For Goals Against Average Scored Over 2.5 {mm_search_dates}",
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
    elif mode_norm == "results_odds":
        yest_weekday_en = yest_mm.strftime("%A")
        yest_eng_date = yest_mm.strftime("%B %d %Y")
        cur_eng_date = now_mm.strftime("%B %d %Y")
        window_label = f"{yest_date} 15:00 MMT to {cur_date} 06:30 MMT"
        ts_yest_odds = _fetch_tipsomatic_day_odds(yest_date, league_hint=topic)
        ts_cur_odds = _fetch_tipsomatic_day_odds(cur_date, league_hint=topic)
        ts_search = _search_bucket_rich(
            f"{topic} {yest_date} {cur_date} {yest_eng_date} {cur_eng_date} 1 X 2 odds results",
            ["tipsomatic.com"],
            "week",
            12,
            "Tipsomatic-ResultsOdds",
            1800,
            search_depth="advanced",
            topic_type="general",
            inspect_odds_pages=True,
        )
        ls_res = _search_bucket_rich(
            f"{topic} results full time score goal minute assist red card {yest_date} {cur_date} {yest_eng_date} {cur_eng_date}",
            [LIVESCORE_DOMAIN, "bbc.com", "skysports.com", "theguardian.com", "espn.com", "fotmob.com"],
            "week",
            15,
            "Results-Scorers",
            1700,
            search_depth="advanced",
            topic_type="news",
        )
        ls_reports = _search_bucket_rich(
            f"{topic} goalscorers scored by minute assist red card full time {yest_date} {cur_date} {yest_eng_date} {cur_eng_date}",
            ["bbc.com", "skysports.com", "theguardian.com", "espn.com", "fotmob.com", LIVESCORE_DOMAIN],
            "week",
            15,
            "Match-Reports",
            1800,
            search_depth="advanced",
            topic_type="news",
        )
        fd_events_txt = _collect_finished_fd_events_for_window(yest_date, cur_date)
        if fd_events_txt:
            ls_res = f"[Verified-Finished-Matches-In-MMT-Window ({window_label})]:\n{fd_events_txt}\n\n[Supplementary-Search-Reports]:\n{ls_res}\n{ls_reports}".strip()
        else:
            ls_res = "\n".join([x for x in (ls_res, ls_reports) if x])
        if ts_yest_odds:
            _cache_prematch_odds(yest_date, ts_yest_odds, competition=topic, source="tipsomatic")
        if ts_cur_odds:
            _cache_prematch_odds(cur_date, ts_cur_odds, competition=topic, source="tipsomatic")
        if ts_search:
            _cache_prematch_odds(yest_date, ts_search, competition=topic, source="tipsomatic_search")
        cached_odds = _load_cached_prematch_odds([yest_date, cur_date])
        odds_parts = [x for x in (
            f"[Target-Result-Window-MMT]: {window_label} (Yesterday: {yest_date} {MYANMAR_WEEKDAYS[yest_mm.weekday()]}, Today morning cutoff: {cur_date} 06:30 MMT)",
            f"[Tipsomatic-Direct-{yest_date}]: {ts_yest_odds}" if ts_yest_odds else "",
            f"[Tipsomatic-Direct-{cur_date}]: {ts_cur_odds}" if ts_cur_odds else "",
            f"[Cached-Prematch-Odds]:\n{cached_odds}" if cached_odds else "",
            ts_search,
        ) if x]
        livescore_txt = "\n".join(odds_parts) or "Odds data မတွေ့ပါ။"
        extra_txt = ls_res or "Result data မတွေ့ပါ။"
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
        if mode_norm in ("preview", "predictions", "post"):
            _cache_prematch_odds(cur_date, f"{livescore_txt}\n{extra_txt}", competition=topic, source=f"bundle_{mode_norm}")
    return {
        "date": cur_date,
        "today_mm": cur_date,
        "yesterday_mm": yest_date,
        "tomorrow_mm": tom_date,
        "mode": mode_norm,
        "livescore": livescore_txt or "LiveScore data မတွေ့ပါ။",
        "extra": extra_txt or "အပို sports source data မတွေ့ပါ။",
    }

FB_PAGE_ID = os.getenv("FB_PAGE_ID", "").strip()
FB_PAGE_ACCESS_TOKEN = os.getenv("FB_PAGE_ACCESS_TOKEN", "").strip()
FOOTBALL_DATA_API_TOKEN = os.getenv("FOOTBALL_DATA_API_TOKEN", "").strip()

_FD_COMPETITION_CODES = ["PL", "BL1", "SA", "PD", "FL1", "CL", "DED", "PPL", "ELC"]
_FD_CACHE: dict[str, tuple[float, list[dict]]] = {}


def _token_words(text: str) -> set[str]:
    clean = re.sub(r"[^a-z0-9\s]+", " ", (text or "").lower())
    alias_map = {
        "dipportivo": "deportivo",
        "depor": "deportivo",
        "coruna": "coruna",
        "la": "coruna",
        "athletic": "athletic",
        "bilbao": "athletic",
    }
    stop = {
        "fc", "cf", "afc", "sc", "united", "utd", "city",
        "real", "sporting", "inter", "ac", "as", "vs", "v", "live", "today", "tomorrow", "club",
    }
    out = set()
    for w in clean.split():
        w2 = alias_map.get(w, w)
        if len(w2) >= 3 and w2 not in stop:
            out.add(w2)
    return out


def _fetch_football_data_matches() -> list[dict]:
    if not FOOTBALL_DATA_API_TOKEN:
        return []
    now_m = time.monotonic()
    cached = _FD_CACHE.get("matches")
    if cached and (now_m - cached[0]) < 75.0:
        return cached[1]

    headers = {"X-Auth-Token": FOOTBALL_DATA_API_TOKEN}
    all_matches: list[dict] = []
    try:
        r = requests.get("https://api.football-data.org/v4/matches", headers=headers, timeout=15)
        if r.status_code == 200:
            data = r.json() if r.text else {}
            ms = data.get("matches") or []
            if isinstance(ms, list):
                all_matches.extend(ms)
    except Exception as e:
        print(f"[sports_worker] football-data /matches error: {e}", flush=True)

    if not all_matches:
        for code in _FD_COMPETITION_CODES:
            try:
                rc = requests.get(
                    f"https://api.football-data.org/v4/competitions/{code}/matches",
                    headers=headers,
                    timeout=12,
                )
                if rc.status_code == 200:
                    d_c = rc.json() if rc.text else {}
                    ms_c = d_c.get("matches") or []
                    if isinstance(ms_c, list):
                        all_matches.extend(ms_c)
            except Exception:
                continue

    _FD_CACHE["matches"] = (now_m, all_matches)
    return all_matches


def _fetch_football_data_match_events(match_id: int | str) -> str:
    if not FOOTBALL_DATA_API_TOKEN or not match_id:
        return ""
    try:
        r = requests.get(
            f"https://api.football-data.org/v4/matches/{match_id}",
            headers={"X-Auth-Token": FOOTBALL_DATA_API_TOKEN},
            timeout=12,
        )
        if r.status_code != 200 or not r.text:
            return ""
        data = r.json() if r.text else {}
        h_name = ((data.get("homeTeam") or {}).get("name") or (data.get("homeTeam") or {}).get("shortName") or "Home").strip()
        a_name = ((data.get("awayTeam") or {}).get("name") or (data.get("awayTeam") or {}).get("shortName") or "Away").strip()
        comp_name = ((data.get("competition") or {}).get("name") or "").strip()
        status = str(data.get("status") or "").upper()
        sc = ((data.get("score") or {}).get("fullTime") or {})
        h_ft = sc.get("home")
        a_ft = sc.get("away")

        event_lines = []
        for g in (data.get("goals") or []):
            scorer = ((g.get("scorer") or {}).get("name") or "").strip()
            assist = ((g.get("assist") or {}).get("name") or "").strip()
            minute = g.get("minute")
            inj = g.get("injuryTime")
            min_txt = f"{minute}+{inj}'" if (minute is not None and inj) else (f"{minute}'" if minute is not None else "")
            g_type = str(g.get("type") or "").upper()
            tag = " (OG)" if "OWN" in g_type else (" (PEN)" if "PENALTY" in g_type else "")
            assist_txt = f" ({assist})" if assist else ""
            if scorer:
                event_lines.append(f"Goal: {min_txt} {scorer}{tag}{assist_txt}".strip())

        for b in (data.get("bookings") or []):
            card = str(b.get("card") or "").upper()
            if "RED" in card:
                player = ((b.get("player") or {}).get("name") or "").strip()
                minute = b.get("minute")
                inj = b.get("injuryTime")
                min_txt = f"{minute}+{inj}'" if (minute is not None and inj) else (f"{minute}'" if minute is not None else "")
                if player:
                    event_lines.append(f"Red Card: {min_txt} {player}".strip())

        if not event_lines and h_ft is None and a_ft is None:
            return ""
        score_txt = f"{h_name} {h_ft} - {a_ft} {a_name}" if (h_ft is not None and a_ft is not None) else f"{h_name} vs {a_name}"
        ev_str = " | ".join(event_lines) if event_lines else "No detailed goal/card events in feed"
        return f"[{comp_name}] {score_txt} ({status}) -> {ev_str}"
    except Exception:
        return ""


def _is_in_mmt_results_window(utc_raw: str, yest_date: str, cur_date: str) -> tuple[bool, str]:
    if not utc_raw:
        return False, ""
    try:
        dt_mm = datetime.fromisoformat(utc_raw.replace("Z", "+00:00")).astimezone(MM_TZ)
        d_str = dt_mm.strftime("%Y-%m-%d")
        in_win = (
            (d_str == yest_date and dt_mm.hour >= 15)
            or (d_str == cur_date and (dt_mm.hour < 6 or (dt_mm.hour == 6 and dt_mm.minute <= 30)))
        )
        return in_win, dt_mm.strftime("%Y-%m-%d %H:%M MMT")
    except Exception:
        return False, ""


def _collect_finished_fd_events_for_window(yest_date: str, cur_date: str) -> str:
    if not FOOTBALL_DATA_API_TOKEN:
        return ""
    matches = _fetch_football_data_matches()
    if not matches:
        return ""
    lines = []
    seen_ids = set()
    for m in matches:
        mid = m.get("id")
        if not mid or mid in seen_ids:
            continue
        status = str(m.get("status") or "").upper()
        if status not in ("FINISHED", "AWARDED", "COMPLETED"):
            continue
        in_win, mm_stamp = _is_in_mmt_results_window(str(m.get("utcDate") or ""), yest_date, cur_date)
        if not in_win:
            continue
        seen_ids.add(mid)
        detail = _fetch_football_data_match_events(mid)
        if detail:
            lines.append(f"[{mm_stamp}] {detail}")
        if len(lines) >= 30:
            break
    return "\n".join(lines)

def _match_football_data_event(topic: str) -> tuple[dict | None, str, bool]:
    matches = _fetch_football_data_matches()
    if not matches:
        return None, "", False

    topic_low = (topic or "").lower()
    parts = re.split(r"\bvs\b|\bv\b|-|–|—", topic_low)
    side_a = _token_words(parts[0]) if len(parts) >= 1 else set()
    side_b = _token_words(parts[1]) if len(parts) >= 2 else set()
    all_q_words = _token_words(topic_low)

    best_match = None
    best_score = 0
    for m in matches:
        home_name = ((m.get("homeTeam") or {}).get("name") or (m.get("homeTeam") or {}).get("shortName") or "").lower()
        away_name = ((m.get("awayTeam") or {}).get("name") or (m.get("awayTeam") or {}).get("shortName") or "").lower()
        h_words = _token_words(home_name)
        a_words = _token_words(away_name)
        hit_a = bool(side_a and (side_a & h_words or side_a & a_words))
        hit_b = bool(side_b and (side_b & h_words or side_b & a_words))
        if side_a and side_b and not (hit_a and hit_b):
            continue
        sc = 0
        if hit_a:
            sc += 4
        if hit_b:
            sc += 4
        sc += len(all_q_words & (h_words | a_words))
        if sc > best_score:
            best_score = sc
            best_match = m

    if not best_match or best_score < 4:
        return None, "", False

    status = str(best_match.get("status") or "").upper()
    minute = best_match.get("minute")
    score_obj = best_match.get("score") or {}
    ft = score_obj.get("fullTime") or {}
    ht = score_obj.get("halfTime") or {}
    h_ft = ft.get("home")
    a_ft = ft.get("away")
    h_ht = ht.get("home")
    a_ht = ht.get("away")

    h_lbl = (best_match.get("homeTeam") or {}).get("name") or "Home"
    a_lbl = (best_match.get("awayTeam") or {}).get("name") or "Away"
    comp_lbl = ((best_match.get("competition") or {}).get("name") or "").strip()

    cur_h = h_ft if h_ft is not None else (h_ht if h_ht is not None else 0)
    cur_a = a_ft if a_ft is not None else (a_ht if a_ht is not None else 0)
    min_str = f"{minute}'" if minute is not None else ""
    ht_str = f" (HT {h_ht}-{a_ht})" if (h_ht is not None and a_ht is not None) else ""
    sig = f"fd:{best_match.get('id')}|{status}|{cur_h}-{cur_a}|ht:{h_ht}-{a_ht}|min:{minute or ''}"
    is_fin = status in ("FINISHED", "AWARDED", "COMPLETED")

    summary = (
        f"[Football-Data.org Structured Feed]\n"
        f"Competition: {comp_lbl}\n"
        f"Match: {h_lbl} vs {a_lbl}\n"
        f"Status: {status} {min_str}\n"
        f"Score: {h_lbl} {cur_h} - {cur_a} {a_lbl}{ht_str}\n"
        f"Match ID: {best_match.get('id')}"
    )
    return best_match, f"{sig} :: {summary}", is_fin


def _collect_live_match_snapshot(topic: str) -> str:
    now_mm = _now_mm_dt()
    cur_date = now_mm.strftime("%Y-%m-%d")
    live_domains = [
        LIVESCORE_DOMAIN,
        "bbc.com",
        "skysports.com",
        "espn.com",
        "theguardian.com",
        "tntsports.co.uk",
    ]
    q1 = f'"{topic}" live score goals red card yellow card minute {cur_date}'
    q2 = f"{topic} live commentary match tracker minute by minute {cur_date}"
    s1 = _search_bucket_rich(
        q1,
        live_domains,
        time_range="day",
        max_results=8,
        label="Live-Score",
        snippet_len=900,
        search_depth="advanced",
        topic_type="news",
    )
    s2 = _search_bucket_rich(
        q2,
        live_domains,
        time_range="day",
        max_results=6,
        label="Live-Tracker",
        snippet_len=750,
        search_depth="basic",
        topic_type="news",
    )
    merged = "\n".join([x for x in (s1, s2) if x]).strip()
    return merged[:7500]


def _build_live_update_message(topic: str, live_snapshot: str, prev_msg: str = "") -> tuple[str, str, bool]:
    now_str = _now_mm_str()
    is_initial = not bool((prev_msg or "").strip())
    prompt = f"""
သင်သည် 'သင်ဇာ (Thinzar)' အမည်ရှိ အားကစား Live Broadcaster ဖြစ်သည်။
လက်ရှိအချိန် (MMT +06:30): {now_str}
ပွဲစဉ် / ခေါင်းစဉ်: "{topic}"
Is Initial Post: {str(is_initial).lower()}

Live Source Data:
{live_snapshot or "Live data မတွေ့သေးပါ။"}

Previous Post History (ရှိပြီးသားစာသားများ - လုံးဝ မဖျက်ပါနှင့်၊ အသစ်ဖြစ်သည့် event ကိုသာ နောက်မှ ထပ်ပေါင်းပါ):
{(prev_msg or "")[:3000]}

အရေးကြီး စည်းမျဉ်းများ:
1. ခဏခဏ update မလုပ်ပါနှင့်။ ပွဲစ (Kickoff)၊ ဂိုး (Goal)၊ အနီကတ် (Red Card)၊ Half Time (HT)၊ Full Time (FT) စသည့် အဓိက ဖြစ်စဉ်များအတွက်သာ block တစ်ခု ရေးပါ။
2. ရှေ့က ရှိပြီးသား update များကို မဖျက်ပါနှင့်၊ ပြန်မရေးပါနှင့်။ အသစ်ဖြစ်လာသော event block ကိုသာ `append_block` ထဲ ထည့်ပေးပါ။
3. Event block ပုံစံကို ရိုးရိုးရှင်းရှင်း ဤပုံစံအတိုင်းသာ ရေးပါ:
   - ပွဲစ (Initial / Kickoff):
     {topic} ပွဲ စတင်နေပါပြီရှင်

     ⚽ Kickoff live
   - ဂိုး (Goal):
     Goal
     37'
     Scorer Name (Assist Name)
     Home Team 4 : 0 Away Team
     (Assist မရှိလျှင် Scorer Name တစ်ခုတည်း ရေးပါ)
   - အနီကတ် (Red Card):
     Red Card
     65'
     Player Name
     Team Name
   - Half Time:
     Half Time
     Home Team 2 : 0 Away Team
   - Full Time:
     Full Time
     Home Team 4 : 1 Away Team
4. Data ထဲတွင် မပါသော ဂိုး၊ ကစားသမား၊ အနီကတ်၊ ရလဒ်ကို လုံးဝ မလုပ်ကြံပါနှင့်။
5. English နာမည်များ (အသင်း၊ ကစားသမား) ကို မြန်မာစာလုံးပေါင်း ဘာသာပြန် မရေးဘဲ English အတိုင်း တစ်မျိုးတည်း ရေးပါ။
6. `has_new_event` ကို ပွဲစ / ဂိုး / အနီကတ် / HT / FT ဖြစ်စဉ်သစ် တကယ်ရှိမှ `true` ထားပါ။ ထူးခြားဖြစ်စဉ်သစ် မရှိလျှင် `has_new_event: false` ဟု ထည့်ပါ။

JSON format တစ်ခုတည်းဖြင့် ပြန်ဖြေပါ:
{{
  "has_new_event": true,
  "signature": "event_type|minute|score|player",
  "is_finished": false,
  "append_block": "..."
}}
"""
    raw, err = _call_sports_ai(prompt, max_tokens=5120)
    if not raw.strip():
        raise RuntimeError(err or "Live AI returned empty response")

    cleaned = re.sub(r"^```(?:json)?\s*\n?", "", raw.strip())
    cleaned = re.sub(r"\n?```\s*$", "", cleaned).strip()

    has_new_event = True
    sig = ""
    is_finished = False
    block_txt = ""
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            has_new_event = bool(parsed.get("has_new_event", True))
            sig = str(parsed.get("signature") or "").strip()
            is_finished = bool(parsed.get("is_finished", False))
            block_txt = str(parsed.get("append_block") or parsed.get("message") or "").strip()
    except Exception:
        block_txt = cleaned

    block_txt = _clean_sports_output_text(block_txt)
    if not has_new_event or not block_txt:
        return "", sig, is_finished

    farewell_line = (
        "ဒီပွဲစဉ်နဲ့ ပတ်သက်ပြီး ဘယ်လိုထင်လဲ။\n\n"
        "comment မှာ ရေးသွားခဲ့ကြဦးနော်။"
    )
    base_prev = (prev_msg or "").strip()
    if farewell_line in base_prev:
        base_prev = base_prev.replace(farewell_line, "").strip()

    if is_initial or not base_prev:
        intro = "မင်္ဂလာပါရှင်\nThe broadcaster မှ သင်ဇာဖြစ်ပါတယ်။"
        kickoff_line = f"{topic} ပွဲ စတင်နေပါပြီရှင်\n\n⚽ Kickoff live"
        if block_txt.startswith("မင်္ဂလာပါရှင်"):
            merged_msg = block_txt
        elif "kickoff live" in block_txt.lower() or "စတင်နေပါပြီ" in block_txt:
            merged_msg = f"{intro}\n\n{block_txt}".strip()
        else:
            merged_msg = f"{intro}\n\n{kickoff_line}".strip()
    else:
        if block_txt in base_prev:
            return "", sig, is_finished
        merged_msg = f"{base_prev}\n\n{block_txt}".strip()

    if is_finished and farewell_line not in merged_msg:
        merged_msg = f"{merged_msg}\n\n{farewell_line}".strip()

    if merged_msg and "#Thebroadcaster" not in merged_msg and mode_norm != "results_odds":
        merged_msg = f"{merged_msg}\n\n#Thebroadcaster #တိုက်ရိုက်ရလဒ် #ဘောလုံး".strip()

    if not sig:
        sig = re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9:\- ]+", " ", block_txt[:220])).strip()

    return merged_msg, sig, is_finished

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


import io
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont


def _load_graphic_font(size: int = 24, bold: bool = False):
    font_candidates = [
        "/usr/share/fonts/truetype/noto/NotoSansMyanmar-Bold.ttf" if bold else "/usr/share/fonts/truetype/noto/NotoSansMyanmar-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansMyanmar-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for fp in font_candidates:
        if fp and os.path.exists(fp):
            try:
                return ImageFont.truetype(fp, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _find_topic_image_url(topic: str, mode: str) -> str:
    if not tavily_client:
        return ""
    try:
        mode_norm = _normalize_mode(mode)
        if mode_norm == "banter":
            q = f"{topic} football player reaction frustrated defeat stadium match"
        elif mode_norm == "post":
            q = f"{topic} post match tactical analysis football stadium match"
        else:
            q = f"{topic} football {mode_norm} stadium match"
        res = tavily_client.search(
            query=q,
            topic="news" if mode in ("breaking", "news", "transfers", "banter") else "general",
            search_depth="basic",
            max_results=6,
            include_images=True,
        )
        imgs = res.get("images") or []
        for im in imgs:
            u = im.get("url") if isinstance(im, dict) else str(im or "")
            u = (u or "").strip()
            if u.startswith("http") and not any(bad in u.lower() for bad in ("logo", "icon", "avatar", "sprite", "svg")):
                return u
    except Exception as e:
        print(f"[sports_worker] Image search warning: {e}", flush=True)
    return ""


def _build_branded_graphic_bytes(topic: str, mode: str) -> bytes:
    w, h = 1200, 630
    img = Image.new("RGB", (w, h), (15, 23, 42))
    draw = ImageDraw.Draw(img)

    # Clean pitch/stadium accent bands
    for y in range(h):
        ratio = y / max(1, h - 1)
        r = int(15 + ratio * 12)
        g = int(23 + ratio * 42)
        b = int(42 + ratio * 38)
        draw.line([(0, y), (w, y)], fill=(r, g, b))

    draw.rectangle([48, 48, w - 48, h - 48], outline=(56, 189, 248), width=2)
    draw.rectangle([72, 76, 330, 122], fill=(2, 132, 199))
    mode_lbl = (mode or "SPORTS").upper()
    draw.text((88, 91), f"THE BROADCASTER | {mode_lbl}", fill=(255, 255, 255))

    clean_topic = re.sub(r"\s+", " ", (topic or "Football Update").strip())[:70]
    words = clean_topic.split()
    lines: list[str] = []
    cur = ""
    for word in words:
        cand = f"{cur} {word}".strip()
        if len(cand) <= 28:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)

    y_cursor = 185
    for ln in lines[:4]:
        draw.text((76, y_cursor), ln, fill=(248, 250, 252))
        y_cursor += 68

    draw.line([(76, h - 110), (w - 76, h - 110)], fill=(148, 163, 184), width=1)
    draw.text((76, h - 88), "#Thebroadcaster", fill=(125, 211, 252))
    draw.text((w - 260, h - 88), "Sports Media Update", fill=(203, 213, 225))

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88, optimize=True)
    return buf.getvalue()


def _prepare_post_photo_bytes(topic: str, mode: str, hook_line: str = "") -> bytes:
    mode_norm = _normalize_mode(mode)
    img_url = _find_topic_image_url(topic, mode_norm)
    src_img = None
    if img_url:
        try:
            r = requests.get(
                img_url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; ThinzarSportsBot/1.0)"},
                timeout=8,
            )
            if r.status_code == 200 and r.content and len(r.content) <= 8_000_000:
                opened = Image.open(io.BytesIO(r.content))
                if opened.width >= 400 and opened.height >= 250:
                    src_img = opened.convert("RGB")
        except Exception as e:
            print(f"[sports_worker] Image download fallback: {e}", flush=True)

    if src_img is None:
        return _build_branded_graphic_bytes(topic, mode_norm)

    target_w, target_h = 1200, 630
    src_ratio = src_img.width / max(1, src_img.height)
    dst_ratio = target_w / target_h
    if src_ratio > dst_ratio:
        new_h = target_h
        new_w = int(target_h * src_ratio)
    else:
        new_w = target_w
        new_h = int(target_w / src_ratio)

    resized = src_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    left = max(0, (new_w - target_w) // 2)
    top = max(0, (new_h - target_h) // 2)
    cropped = resized.crop((left, top, left + target_w, top + target_h))
    contrast_boost = 1.18 if mode_norm == "banter" else 1.06
    cropped = ImageEnhance.Contrast(cropped).enhance(contrast_boost)

    overlay = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    band_h = 210 if mode_norm == "banter" else 140
    max_alpha = 215 if mode_norm == "banter" else 165
    band_rgb = (24, 12, 24) if mode_norm == "banter" else (15, 23, 42)
    for y in range(target_h - band_h, target_h):
        alpha = int(((y - (target_h - band_h)) / float(band_h)) * max_alpha)
        odraw.line([(0, y), (target_w, y)], fill=(band_rgb[0], band_rgb[1], band_rgb[2], alpha))

    f_badge = _load_graphic_font(20, bold=True)
    f_hook = _load_graphic_font(34, bold=True)
    badge_bg = (225, 29, 72, 235) if mode_norm == "banter" else (2, 132, 199, 220)
    badge_txt = "THE BROADCASTER | BANTER" if mode_norm == "banter" else "#Thebroadcaster"
    badge_w = 340 if mode_norm == "banter" else 220
    odraw.rounded_rectangle([28, target_h - band_h + 18, 28 + badge_w, target_h - band_h + 62], radius=10, fill=badge_bg)
    odraw.text((42, target_h - band_h + 26), badge_txt, font=f_badge, fill=(255, 255, 255, 255))

    if mode_norm == "banter":
        clean_hook = re.sub(r"\s+", " ", (hook_line or topic or "").strip())[:95]
        has_my = bool(re.search(r"[\u1000-\u109F]", clean_hook))
        if has_my and getattr(f_hook, "path", None) is None:
            clean_hook = re.sub(r"[^\x20-\x7E]+", " ", (topic or "Banter Alert")).strip()
        if clean_hook:
            words = clean_hook.split()
            lines_h: list[str] = []
            cur = ""
            lim = 26 if has_my else 36
            for w_item in words:
                cand = f"{cur} {w_item}".strip()
                if len(cand) <= lim:
                    cur = cand
                else:
                    if cur:
                        lines_h.append(cur)
                    cur = w_item
            if cur:
                lines_h.append(cur)
            y_h = target_h - band_h + 74
            for ln in lines_h[:2]:
                odraw.text((32, y_h), ln, font=f_hook, fill=(255, 250, 240, 255))
                y_h += 46

    final_img = Image.alpha_composite(cropped.convert("RGBA"), overlay).convert("RGB")
    out_buf = io.BytesIO()
    final_img.save(out_buf, format="JPEG", quality=88, optimize=True)
    return out_buf.getvalue()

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
            "social media ပေါ်က ပရော်ဖက်ရှင်နယ် မြန်မာဘောလုံးပွဲ သုံးသပ်သူတစ်ဦးလို ကျယ်ကျယ်ပြန့်ပြန့်၊ ရှင်းလင်းပြတ်သားပြီး ပရိသတ်တွေ comment ထဲ ဆွေးနွေးငြင်းခုန်ချင်စိတ် ပေါ်လာအောင် banter/stirring tone လေး ထည့်ပြီး ပွဲကြိုသုံးသပ်ချက် ရေးပါ။ "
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
            "ပေးထားသော source data ထဲက ပွဲပြီးသုံးသပ်ချက်များ (အထူးသဖြင့် tactical analysis, pundit/analyst/manager/player သုံးသပ်ချက်များ) ကို အခြေခံ၍ "
            "ကိုယ်ပိုင်စိတ်ကူးယဉ် ခန့်မှန်းချက်များ မထည့်ဘဲ source တွေရဲ့ တကယ်သုံးသပ်ခဲ့တဲ့ အချက်တွေကို မြန်မာဘာသာသို့ သဘာဝကျကျ ဘာသာပြန်/ပြန်လည်သုံးသပ် ရေးသားပါ။ "
            "သုံးသပ်ချက်ကို တည်ငြိမ်ခြောက်သွေ့နေမယ့်အစား ပရိသတ်တွေ စနောက်ဆွေးနွေးချင်စိတ် ပေါ်လာအောင် ထိမိတဲ့ banter/stirring အငွေ့အသက်လေး ထည့်ရေးပါ (အချက်အလက်ကတော့ source data ထဲက အတိုင်းသာ ဖြစ်ရမည်):\n"
            "- ပုံသေနံပါတ်စဉ်/ပုံစံတစ်ခုတည်းကို အတင်းမချုပ်ဘဲ ဆောင်းပါးအကြောင်းအရာအလိုက် ဖတ်ရလွယ်ပြီး engagement ကောင်းအောင် (hook စာကြောင်း + အဓိက tactical takeaways + comment ဆွေးနွေးမေးခွန်း) စီးဆင်းအောင် ရေးပါ။\n"
            "- Source data ထဲ ပါဝင်သော tactical analysis (pressing, build-up, space control, transitions, in-game tweaks, key moments) ကို အသေးစိတ် ဦးစားပေး ဖော်ပြပါ။\n"
            "- Pundit, analyst, manager, player အမည်များနှင့် tactical terms (ဥပမာ high press, low block, half-space, rest defence, pivot, transition, counter-press, xG, build-up) များကို English အတိုင်း တိတိကျကျ ထည့်ရေးပြီး မြန်မာလို ရှင်းပြပါ။\n"
            "- Source data ထဲတွင် မပါသော အချက်အလက်၊ quote၊ rating သို့မဟုတ် ပွဲကြို ခန့်မှန်းချက်များကို လုံးဝ မထည့်ပါနှင့်။"
        ),
        "news": (
            "သတင်းပုံစံ သက်သက်ဖြင့် စိတ်ဝင်စားစေမယ့် မြန်မာခေါင်းစဉ်ကို ရှေ့တင်ပြီး "
            "အဓိက သတင်းအချက်အလက်များ (ဒဏ်ရာ/လူစာရင်း/အသင်းသတင်း) ကို တိုတိုတုတ်တုတ် ရှင်းလင်းစွာ ရေးပါ။ "
            "Analysis သို့မဟုတ် ရှည်လျားသော ဝေဖန်သုံးသပ်ချက် section များ မထည့်ပါနှင့်။ စာသားအားလုံးကို မြန်မာဘာသာဖြင့်သာ ရေးပါ။"
        ),
        "transfers": (
            "အပြောင်းအရွှေ့ သတင်းပုံစံဖြင့် စိတ်ဝင်စားစေမယ့် မြန်မာခေါင်းစဉ်ကို ရှေ့တင်ပြီး "
            "ကစားသမား၊ အသင်း၊ သဘောတူညီမှု/အခြေအနေ ကို တိုတိုရှင်းရှင်း သတင်းဆန်ဆန် ရေးပါ။ "
            "Analysis section များ မထည့်ပါနှင့်။ စာသားအားလုံးကို မြန်မာဘာသာဖြင့်သာ ရေးပါ။"
        ),
        "daily": (
            "နေ့စဉ် သတင်းအနှစ်ချုပ်ပုံစံဖြင့် စိတ်ဝင်စားစေမယ့် မြန်မာခေါင်းစဉ်ကို ရှေ့တင်ပြီး "
            "အဓိက ဖြစ်စဉ်/ရလဒ်များကို တိုတိုတုတ်တုတ် ဖတ်ရလွယ်အောင် ရေးပါ။ "
            "Analysis section များ မထည့်ပါနှင့်။ စာသားအားလုံးကို မြန်မာဘာသာဖြင့်သာ ရေးပါ။"
        ),
        "debate": (
            "နှစ်ဖက် အမြင်ဆွေးနွေးခန်း (Debate) ကဏ္ဍအတွက် ပရိသတ်တွေ စိတ်ဝင်တစား ဝင်ငြင်းကြမယ့် banter/stirring tone ဖြင့် အချက်အလက်အခြေခံ သုံးသပ်ချက် ကျယ်ကျယ်ပြန့်ပြန့် ရေးပါ။ "
            "Data၊ ဖောင်၊ H2H၊ stats နှင့် ဒဏ်ရာ/ပွဲပယ် အခြေအနေများကို အခြေခံ၍ နှစ်ဖက် အမြင်များ၊ "
            "နည်းဗျူဟာ/လူစာရင်း နှိုင်းယှဉ်ချက် နှင့် နောက်ဆုံး ခန့်မှန်းရလဒ် တစ်ခုကို ပြတ်သားစွာ ဖော်ပြပါ။ စာသားအားလုံးကို မြန်မာဘာသာဖြင့်သာ ရေးပါ။"
        ),
        "breaking": (
            "Breaking News သတင်းပုံစံဖြင့် စိတ်ဝင်စားစေမယ့် မြန်မာခေါင်းစဉ်ကို ရှေ့တင်ပြီး "
            "ဖြစ်ပေါ်နေသော သတင်းအချက်အလက်များကို တိုတိုတုတ်တုတ် ရှင်းလင်းပြတ်သားစွာ ရေးပါ။ "
            "Analysis သို့မဟုတ် ရှည်လျားသော သုံးသပ်ချက် section များ မထည့်ပါနှင့်။ "
            "Data ထဲတွင် မပါသော အချက်အလက်များကို မရေးပါနှင့်။ စာသားအားလုံးကို မြန်မာဘာသာဖြင့်သာ ရေးပါ (English အသင်း/ကစားသမား နာမည်များသာ English အတိုင်း ထားပါ)။"
        ),
        "banter": (
            "ဘောလုံး troll/banter page ပုံစံဖြင့် ပွဲဆူပြီး comment engagement တက်လာစေမယ့် post ရေးပါ:\n"
            "- အဖွင့်မှာပဲ short punchy hook (တိုတိုပြတ်ပြတ် ထိမိတဲ့ စနောက်/သရော်စာကြောင်း — ဥပမာ အခြေအနေမပြောင်းလဲသေးတာ၊ မျှော်လင့်ချက်နဲ့ လက်တွေ့ကွာဟချက်၊ ဖိအားဝင်နေပုံမျိုး) ကို ရှေ့တင်ပါ။\n"
            "- Source data ထဲက တကယ်ဖြစ်ပျက်ခဲ့တဲ့ ရလဒ်၊ stats၊ form၊ ဒဏ်ရာ/ကစားပုံ သို့မဟုတ် pundit/manager မှတ်ချက်များကို အခြေခံပြီး စနောက်/ဆွပေးပါ (data ထဲ မပါတဲ့ အချက်အလက်၊ ရလဒ် သို့မဟုတ် quote ကို လုံးဝ မလုပ်ကြံပါနှင့်)။\n"
            "- ရှည်လျားတဲ့ ခန့်မှန်းချက်အရှည်ကြီး မရေးဘဲ ဖတ်ရလွယ်ပြီး ထိမိတဲ့ paragraph တိုများဖြင့် ရေးပါ၊ အဆုံးသတ်မှာ ပရိသတ်တွေ ဝင်ငြင်း/စနောက်ကြမယ့် မေးခွန်းတစ်ခု ထည့်ပါ။"
        ),
        "results_odds": (
            f"လက်ရှိ မြန်မာစံတော်ချိန်ရက်စွဲမှာ ({today_mm}) ဖြစ်ပြီး ယမန်နေ့ရက်စွဲမှာ ({(_now_mm_dt() - timedelta(days=1)).strftime('%Y-%m-%d')}) ဖြစ်သည်။\n"
            f"ယူရမယ့် အချိန်အပိုင်းအခြားမှာ မြန်မာစံတော်ချိန် (MMT +06:30) အရ ယမန်နေ့ ({(_now_mm_dt() - timedelta(days=1)).strftime('%Y-%m-%d')}) ညနေ 3:00 (15:00 MMT) မှ စတင်၍ ယနေ့ ({today_mm}) မနက် 6:30 (06:30 MMT) အတွင်း အမှန်တကယ် ပြီးဆုံးခဲ့သော (Full Time / FT) ပွဲစဉ်များသာ ဖြစ်သည်။\n"
            f"ထို ({(_now_mm_dt() - timedelta(days=1)).strftime('%Y-%m-%d')} 15:00 MMT မှ {today_mm} 06:30 MMT) window ပြင်ပရှိ ပွဲဟောင်းများ သို့မဟုတ် ယနေ့ညနေ/ညပိုင်း ယှဉ်ပြိုင်မည့်ပွဲများကို လုံးဝ မထည့်ပါနှင့်။\n"
            "အပေါ်နိဒါန်းစာ၊ အောက်သုံးသပ်ချက် section၊ နောက်ဆက်တွဲစာကြောင်း သို့မဟုတ် ရှည်လျားသော စကားပြေများ လုံးဝ မရေးပါနှင့်။\n"
            "အောက်ပါ format အတိုင်းသာ တိတိကျကျ ဖော်ပြပါ:\n"
            "📊 ယမန်နေ့ <League/Cup Name> ပွဲပြီးရလဒ်များ\n\n"
            "• Home Team X - Y Away Team\n"
            "- ⚽ Scorer Minute' (Assist Name)\n"
            "- 🟥 Red Card Player Minute'\n"
            "- ပေါက်ဈေး: 1.62 / 4.42 / 4.90\n\n"
            f"စည်းမျဉ်းများ:\n"
            f"- Football-Data-Events၊ LiveScore Data နှင့် Additional Sports Sources Data ({(_now_mm_dt() - timedelta(days=1)).strftime('%Y-%m-%d')} 15:00 MMT မှ {today_mm} 06:30 MMT) ထဲတွင် တွေ့ရှိသော ဂိုးသွင်းသူ (goalscorers)၊ မိနစ်၊ assist နှင့် red card / sending off အချက်အလက်များကို ပွဲစဉ်အောက်တွင် ထည့်ဖော်ပြပါ။\n"
            "- ဂိုးသွင်းသူ/မိနစ်/assist/red card ပါရှိသော ပွဲများအတွက် '- ⚽ Scorer Minute' (Assist Name)' သို့မဟုတ် '- ⚽ Scorer Minute'' ဖြင့် ရှိသည့်အတိုင်း ထည့်ပါ (assist မပါလျှင် '- ⚽ Scorer Minute'' ဟုသာ ရေးပါ؛ ဂိုးသွင်းသူ/မိနစ် အချက်အလက် မရှိလျှင် '- ⚽' လိုင်းကို လုံးဝ မထည့်ပါနှင့်၊ မလုပ်ကြံပါနှင့်)။\n"
            "- ပေါက်ဈေး ကို 1 / X / 2 ဈေးကိန်းဂဏန်း ၃ ခု တွေ့ရှိလျှင် '- ပေါက်ဈေး: X.XX / Y.YY / Z.ZZ' ဟု ရေးပါ (မတွေ့လျှင် '- ပေါက်ဈေး: မတွေ့ရှိပါ')။ '- ⚽' ဘေးတွင် ပေါက်ဈေးဂဏန်းများ လုံးဝ မရေးပါနှင့်။\n"
            "- အသင်း/ကစားသမား နာမည်များကို English အတိုင်းသာ ရေးပါ။"
        ),
        "predictions": (
            f"ဘောလုံးပွဲ ခန့်မှန်းချက်များ ကဏ္ဍအတွက် မြန်မာစံတော်ချိန် လက်ရှိအချိန် ({now_str})၊ ယနေ့ MM date ({today_mm}) နှင့် နောက်တစ်နေ့ MM date ({tomorrow_mm}) တို့ကို တိတိကျကျ အသုံးပြုပြီး ရှာဖွေစစ်ဆေးပါ။ "
            f"ဥရောပပွဲစဉ်များ၏ ညဦးပိုင်း၊ ညနက်ပိုင်း (late night) နှင့် နောက်တစ်နေ့ မနက်အစောပိုင်း (early morning MMT +06:30) ပွဲစဉ်များကိုလည်း MMT အချိန်အလိုက် မှန်ကန်စွာ စစ်ထုတ်ပါ။ "
            f"ကန်ပြီးသား ပွဲရလဒ်များ (FT / Full Time / completed results) သို့မဟုတ် သက်ဆိုင်ရာရက်စွဲ/အချိန်နှင့် မကိုက်ညီသော ပွဲစဉ်ဟောင်းများကို ခန့်မှန်းချက်ထဲ လုံးဝ မထည့်ပါနှင့်။ "
            f"Topic ထဲတွင် 'today' သို့မဟုတ် ယနေ့ရက်စွဲ ({today_mm}) ပါရှိပါက ယနေ့ ({today_mm}) MM date အခြေခံ ညဦး/ညနက်/နောက်တစ်နေ့မနက်အစောပိုင်းအထိ ကန်မည့် ပွဲစဉ်များကို စစ်ထုတ်ဖော်ပြပါ — ကန်ပြီးသားပွဲများကို လုံးဝ မထည့်ပါနှင့်။ "
            f"'tomorrow' သို့မဟုတ် မနက်ဖန်ရက်စွဲ ({tomorrow_mm}) သီးသန့် ပါရှိမှသာ မနက်ဖန် ({tomorrow_mm}) ပွဲစဉ်များကို ဖော်ပြပါ။ Topic ထဲ ရက်စွဲမပါမှသာ ယနေ့ ({today_mm}) နှင့် မနက်ဖန် ({tomorrow_mm}) ခွဲဖော်ပြပါ။ "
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
4. စာသားအားလုံး (ခေါင်းစဉ်၊ အချက်အလက်၊ စကားပြေများ) ကို သဘာဝကျပြီး ပရော်ဖက်ရှင်နယ်ဆန်သော မြန်မာဘာသာဖြင့် ရေးပါ။ — English စာပိုဒ်/အသေးစိတ်များ မရေးပါနှင့်။ သို့သော် English နာမည်များ (အသင်းအမည်၊ ကစားသမားအမည်၊ နည်းပြအမည်၊ pundit/analyst အမည်၊ ကွင်းအမည်၊ ပြိုင်ပွဲအမည်၊ channel/broadcast အမည်များ — ဥပမာ Manchester United, Manchester City, Chelsea, Arsenal, Liverpool, Real Madrid, Barcelona, Premier League, Sky Sports) ကို မြန်မာစာလုံးပေါင်း ဘာသာပြန်/အသံထွက် မရေးပါနှင့်၊ မြန်မာနာမည်နှင့် English နာမည် နှစ်မျိုးတွဲ မရေးပါနှင့်။ English အတိုင်း တစ်မျိုးတည်း တိတိကျကျ ထည့်ရေးပါ။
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

        mode_tag_map = {
            "predictions": "#ဘောလုံးခန့်မှန်းချက် #အားကစား",
            "preview": "#ပွဲကြိုသုံးသပ်ချက် #ဘောလုံးသတင်း",
            "post": "#ပွဲပြီးသုံးသပ်ချက် #ဘောလုံး",
            "news": "#ဘောလုံးသတင်း #အားကစားသတင်း",
            "transfers": "#အပြောင်းအရွှေ့ #ဘောလုံးသတင်း",
            "daily": "#နေ့စဉ်သတင်း #ဘောလုံးသတင်း",
            "debate": "#ဘောလုံးဆွေးနွေးခန်း #ဘောလုံး",
            "live": "#တိုက်ရိုက်ရလဒ် #ဘောလုံး",
            "breaking": "#နောက်ဆုံးရသတင်း #ဘောလုံးသတင်း",
            "banter": "#ပွဲရှာမယ် #ဘောလုံး",
            "results_odds": "#ပွဲပြီးရလဒ် #ဘောလုံး",
        }
        topic_low = (topic or "").lower()
        if any(k in topic_low for k in ("premier", "epl")):
            league_tag = "#ပရီးမီးယားလိဂ်"
        elif any(k in topic_low for k in ("la liga", "laliga")):
            league_tag = "#လာလီဂါ"
        elif "bundesliga" in topic_low:
            league_tag = "#ဘွန်ဒက်စ်လီဂါ"
        elif "serie a" in topic_low:
            league_tag = "#စီးရီးအေ"
        elif any(k in topic_low for k in ("champions league", "ucl")):
            league_tag = "#ချန်ပီယံလိဂ်"
        else:
            league_tag = "#ဘောလုံးပွဲ"

        # Derive topic tags dynamically from the searched topic itself
        skip_tokens = {
            "today", "tomorrow", "live", "news", "preview", "post", "match",
            "vs", "v", "fc", "cf", "afc", "sc", "united", "city", "the", "and",
            "for", "in", "on", "of", "to", "with", "transfer", "transfers",
            "breaking", "predictions", "prediction", "debate", "daily",
        }
        topic_tags: list[str] = []
        for raw_part in re.split(r"\bvs\b|\bv\b|,|/|\|", topic or "", flags=re.I):
            cleaned_words = [
                re.sub(r"[^A-Za-z0-9]+", "", w)
                for w in raw_part.strip().split()
            ]
            kept = [w.capitalize() for w in cleaned_words if w and w.lower() not in skip_tokens and len(w) >= 2]
            if kept:
                tag_str = "#" + "".join(kept[:2])
                if tag_str not in topic_tags and len(tag_str) > 1:
                    topic_tags.append(tag_str)
            if len(topic_tags) >= 2:
                break

        topic_tags_str = (" " + " ".join(topic_tags)) if topic_tags else ""
        hashtags_line = f"#Thebroadcaster {league_tag} {mode_tag_map.get(mode, '#ဘောလုံးသတင်း')}{topic_tags_str}"
        body_txt = (pkg.get("content") or "").strip()
        dup_patterns = [
            r"^မင်္ဂလာပါရှင်\s*\n+",
            r"^The broadcaster မှ သင်ဇာဖြစ်ပါတယ်။\s*\n+",
            r"^[^\n]*(?:ပွဲစဉ်များရဲ့ လက်ရှိအခြေအနေနဲ့ ဈေးနှိုင်းယှဉ် ခန့်မှန်းချက်များကို တင်ဆက်လိုက်ပါတယ်ရှင်။|ပွဲကြိုသုံးသပ်ချက်များကို တင်ဆက်လိုက်ရပါတယ်ရှင်။|ပွဲပြီးသုံးသပ်ချက်များကို တင်ဆက်ပေးလိုက်ပါတယ်ရှင်။)\s*\n+",
            r"^ဒီနေ့[^\n]*သုံးသပ်ခန့်မှန်းချက်\s*\n+",
        ]
        for pat in dup_patterns:
            body_txt = re.sub(pat, "", body_txt, count=1).strip()

        # Remove any existing 'သင်ဇာ' inside body so 'သင်ဇာ' appears once at the closing sign-off
        body_txt = re.sub(r"သင်ဇာ့ရဲ့\s*page\s*ကို", "ဒီ page ကို", body_txt)
        body_txt = re.sub(r"သင်ဇာ့?", "", body_txt)
        body_txt = re.sub(r"[ \t]{2,}", " ", body_txt)
        body_txt = re.sub(r"\n{3,}", "\n\n", body_txt).strip()

        q_bank = {
            "preview": "ဒီပွဲမှာ ပထမဆုံးဂိုးကို ဘယ်သူသွင်းမယ်ထင်လဲ။",
            "post": "ဒီဒိုင်ဆုံးဖြတ်ချက်နဲ့ ပွဲရလဒ်အပေါ် ဘယ်လိုမြင်လဲ။",
            "debate": "ဒီနှစ်သင်း ယှဉ်ပြိုင်ရင် ဘယ်ဘက်က အသာစီးရမယ်ထင်လဲ။",
            "transfers": "ဒီ transfer သတင်းက အသင်းအတွက် တကယ်လိုအပ်တဲ့ ဖြည့်ဆည်းမှု ဖြစ်နိုင်လား။",
            "breaking": "ဒီသတင်းက ဘယ်လောက်အထိ သက်ရောက်မှု ရှိနိုင်လဲ။",
            "banter": "ဒီလိုအခြေအနေမျိုးမှာ ဘယ်သူ့ကို mention ခေါ်ဖို့ အရင်ဆုံးသတိရလဲ",
            "results_odds": "ယမန်နေ့ ရလဒ်တွေထဲမှာ ဘယ်ပွဲက အံ့အားအသင့်ဆုံး ဖြစ်ခဲ့လဲ။",
            "news": "ဒီအခြေအနေအပေါ် ပရိသတ်တွေရဲ့ အမြင်ကို comment မှာ ပြောပြသွားပါဦး။",
            "daily": "ဒီနေ့သတင်းတွေထဲမှာ ဘယ်အကြောင်းအရာကို အစိတ်ဝင်စားဆုံးလဲ။",
            "predictions": "ဒီနေ့ပွဲစဉ်တွေထဲမှာ ဘယ်အသင်းတွေ အနိုင်ရမယ်လို့ ခန့်မှန်းမိလဲ။",
        }
        engage_q = q_bank.get(mode, "ဒီအကြောင်းအရာအပေါ် ဘယ်လိုထင်လဲ။ comment မှာ ရေးသွားခဲ့ကြဦးနော်။")
        closing_block = f"{engage_q}\nသဘောကျတယ်ဆို ဒီ page ကို Like and Follow လုပ်သွားကြဦးနော် — သင်ဇာ"

        if "Like and Follow" not in body_txt:
            body_txt = f"{body_txt}\n\n{closing_block}".strip()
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

        notify_token = MAIN_BOT_TOKEN or SPORTS_BOT_TOKEN
        detailed_modes = {"preview", "debate", "post"}
        if mode in detailed_modes:
            full_msg = f"မင်္ဂလာပါရှင်\nThe broadcaster မှ သင်ဇာဖြစ်ပါတယ်။\n\n{body_txt}".strip()
        elif mode == "results_odds":
            m_chart = re.search(r"📊[^\n]*\n[\s\S]*", body_txt)
            clean_res = m_chart.group(0).strip() if m_chart else body_txt
            clean_res = re.sub(r"\n*🔍\s*သုံးသပ်ချက်[\s\S]*?(?=\n*ယမန်နေ့ ရလဒ်တွေထဲမှာ|\n*#Thebroadcaster|$)", "", clean_res).strip()
            clean_res = re.sub(r"\n*နောက်ထပ် ရလဒ်အချက်အလက်များ[^\n]*", "", clean_res).strip()
            clean_res = re.sub(r"\n*ယမန်နေ့ ရလဒ်တွေထဲမှာ[^\n]*", "", clean_res).strip()
            clean_res = re.sub(r"\n*သဘောကျတယ်ဆို ဒီ page ကို Like and Follow[^\n]*", "", clean_res).strip()
            clean_res = re.sub(r"(?:\n*#[A-Za-z0-9_\u1000-\u109F]+(?:\s+#[A-Za-z0-9_\u1000-\u109F]+)*)+\s*$", "", clean_res).strip()
            # Fix malformed "- ⚽ 1.68 / 1.90 / 1.48" lines into "- ပေါက်ဈေး: ..." or drop if no player name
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
            # Headline-first concise post for breaking / transfers / news / daily / predictions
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
            if notify_token and req_by:
                _send_telegram_text(notify_token, req_by, f"{live_msg}{fb_status_note}".strip())
        elif mode == "results_odds" and single_platform == "facebook":
            yest_key = (
                (bundle.get("yesterday_mm") if isinstance(bundle, dict) else "")
                or (_now_mm_dt() - timedelta(days=1)).strftime("%Y-%m-%d")
            )
            ev_blob = f"{(bundle.get('livescore') if isinstance(bundle, dict) else '')} {(bundle.get('extra') if isinstance(bundle, dict) else '')}".lower()
            has_real_res = bool(
                (yest_key and yest_key in ev_blob)
                or re.search(r"\b\d{1,2}\s*[-–:]\s*\d{1,2}\b", ev_blob)
                or any(k in ev_blob for k in ("full time", "ft ", "goal", "scorer", "red card"))
            )
            force_post = os.getenv("FORCE_RESULTS_ODDS_POST", "").strip().lower() in ("1", "true", "yes")

            if not has_real_res and not force_post:
                skip_note = f"⏭️ Skipped daily results_odds ({yest_key}): ယမန်နေ့ ပွဲပြီးရလဒ် အချက်အလက် မတွေ့ရှိပါ။"
                supabase.table("sports_media_jobs").update({
                    "status": "skipped",
                    "updated_at": _now_mm_dt().isoformat(),
                    "source_bundle": bundle,
                    "draft_message": full_msg,
                    "output_facebook": full_msg,
                    "error_log": "No match result data found for yesterday",
                    "delivered": False,
                }).eq("id", job_id).execute()
                if notify_token and req_by:
                    _send_telegram_text(notify_token, req_by, skip_note)
                print(f"[sports_worker] {skip_note}", flush=True)
                return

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
                if notify_token and req_by:
                    _send_telegram_text(notify_token, req_by, f"✅ Auto-Published FB Post (Job #{job_id})\n{fb_info}\n\n{full_msg}")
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
                if notify_token and req_by:
                    _send_telegram_text(notify_token, req_by, f"❌ Auto-Publish FB Failed (Job #{job_id}): {fb_info}")
        elif single_platform == "facebook":
            first_hook = ""
            if mode == "banter":
                first_hook = next((ln.strip() for ln in body_txt.splitlines() if ln.strip() and not ln.strip().startswith("#")), topic)
            photo_bytes = _prepare_post_photo_bytes(topic, mode, hook_line=first_hook) if mode != "live" else b""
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
            if notify_token and req_by:
                if mode != "live" and photo_bytes:
                    _send_telegram_photo_with_markup(
                        notify_token,
                        req_by,
                        photo_bytes,
                        full_msg,
                        reply_markup=approval_markup,
                    )
                else:
                    _send_telegram_with_markup(
                        notify_token,
                        req_by,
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


import hashlib
import xml.etree.ElementTree as ET

_BREAKING_RSS_FEEDS = [
    ("BBC Sport", "https://feeds.bbci.co.uk/sport/football/rss.xml"),
    ("Sky Sports", "https://www.skysports.com/rss/11095"),
    ("The Guardian", "https://www.theguardian.com/football/rss"),
]
_BREAKING_KEYWORDS = (
    "breaking", "official", "confirmed", "transfer", "deal", "signed", "sign",
    "sacked", "dismissed", "appointed", "manager", "injury", "injured",
    "ruled out", "surgery", "ban", "banned", "suspended", "suspension",
    "release clause", "medical", "contract",
)
_LAST_BREAKING_POLL_TS = 0.0
_LAST_THE_NEWS_API_TS = 0.0
_THE_NEWS_API_DAY_KEY = ""
_THE_NEWS_API_DAY_COUNT = 0
_THE_NEWS_API_MAX_DAILY = 25


def _fetch_rss_breaking_items(limit_per_feed: int = 12) -> list[dict]:
    items: list[dict] = []
    headers = {"User-Agent": "Mozilla/5.0 (compatible; ThinzarSportsBot/1.0)"}
    for src_name, feed_url in _BREAKING_RSS_FEEDS:
        try:
            r = requests.get(feed_url, headers=headers, timeout=10)
            if r.status_code != 200 or not r.text:
                continue
            root = ET.fromstring(r.text)
            for elem in root.iter():
                tag = elem.tag.lower().split("}")[-1]
                if tag not in ("item", "entry"):
                    continue
                title = ""
                link = ""
                desc = ""
                pub = ""
                for ch in elem:
                    ctag = ch.tag.lower().split("}")[-1]
                    txt = (ch.text or "").strip()
                    if ctag == "title" and not title:
                        title = txt
                    elif ctag == "link" and not link:
                        link = txt or (ch.attrib.get("href") or "").strip()
                    elif ctag in ("description", "summary", "content") and not desc:
                        desc = re.sub(r"<[^>]+>", " ", txt)
                        desc = re.sub(r"\s+", " ", desc).strip()
                    elif ctag in ("pubdate", "published", "updated") and not pub:
                        pub = txt
                if title:
                    items.append({
                        "source": src_name,
                        "title": title,
                        "link": link,
                        "summary": desc[:400],
                        "published_at": pub,
                    })
                if len([x for x in items if x["source"] == src_name]) >= limit_per_feed:
                    break
        except Exception as e:
            print(f"[sports_worker] RSS fetch warning ({src_name}): {e}", flush=True)
    return items


def _fetch_the_news_api_items(query: str = "football transfer injury manager official") -> list[dict]:
    global _LAST_THE_NEWS_API_TS, _THE_NEWS_API_DAY_KEY, _THE_NEWS_API_DAY_COUNT
    if not THENEWSAPI_TOKEN:
        return []
    now_mm = _now_mm_dt()
    day_key = now_mm.strftime("%Y-%m-%d")
    if _THE_NEWS_API_DAY_KEY != day_key:
        _THE_NEWS_API_DAY_KEY = day_key
        _THE_NEWS_API_DAY_COUNT = 0

    if _THE_NEWS_API_DAY_COUNT >= _THE_NEWS_API_MAX_DAILY:
        return []

    now_mono = time.monotonic()
    if _LAST_THE_NEWS_API_TS and (now_mono - _LAST_THE_NEWS_API_TS) < 2700.0:
        return []

    _LAST_THE_NEWS_API_TS = now_mono
    _THE_NEWS_API_DAY_COUNT += 1

    try:
        r = requests.get(
            "https://api.thenewsapi.com/v1/news/all",
            params={
                "api_token": THENEWSAPI_TOKEN,
                "categories": "sports",
                "language": "en",
                "search": query,
                "sort": "published_at",
                "limit": 10,
            },
            timeout=15,
        )
        if r.status_code != 200:
            print(f"[sports_worker] TheNewsAPI HTTP {r.status_code}: {(r.text or '')[:160]}", flush=True)
            return []
        payload = r.json() if r.text else {}
        rows = payload.get("data") or []
        out: list[dict] = []
        for row in rows[:10]:
            title = (row.get("title") or "").strip()
            link = (row.get("url") or "").strip()
            desc = (row.get("description") or row.get("snippet") or "").strip()
            src_lbl = (row.get("source") or "TheNewsAPI").strip()
            pub = (row.get("published_at") or "").strip()
            if title:
                out.append({
                    "source": f"TheNewsAPI:{src_lbl}",
                    "title": title,
                    "link": link,
                    "summary": re.sub(r"\s+", " ", desc)[:400],
                    "published_at": pub,
                })
        return out
    except Exception as e:
        print(f"[sports_worker] TheNewsAPI fetch error: {e}", flush=True)
        return []


def _is_breaking_candidate(item: dict) -> bool:
    hay = f"{item.get('title', '')} {item.get('summary', '')}".lower()
    return any(kw in hay for kw in _BREAKING_KEYWORDS)


def _breaking_dedup_key(item: dict) -> str:
    link = (item.get("link") or "").strip().lower()
    if link:
        return hashlib.sha256(link.encode("utf-8")).hexdigest()[:32]
    title_norm = re.sub(r"\W+", " ", (item.get("title") or "").lower()).strip()
    return hashlib.sha256(title_norm.encode("utf-8")).hexdigest()[:32]


def _already_seen_breaking(dedup_key: str) -> bool:
    if not supabase or not dedup_key:
        return False
    try:
        res = (
            supabase.table("sports_breaking_seen")
            .select("id")
            .eq("dedup_key", dedup_key)
            .limit(1)
            .execute()
        )
        return bool(res.data)
    except Exception as e:
        print(f"[sports_worker] Breaking seen lookup warning: {e}", flush=True)
        return False


def _mark_seen_breaking(item: dict, dedup_key: str, job_id=None):
    if not supabase or not dedup_key:
        return
    try:
        supabase.table("sports_breaking_seen").upsert({
            "dedup_key": dedup_key,
            "source_name": (item.get("source") or "")[:120],
            "title": (item.get("title") or "")[:300],
            "url": (item.get("link") or "")[:500],
            "published_at": (item.get("published_at") or "")[:120],
            "job_id": job_id,
        }, on_conflict="dedup_key").execute()
    except Exception as e:
        print(f"[sports_worker] Breaking seen save warning: {e}", flush=True)


def _poll_breaking_news():
    global _LAST_BREAKING_POLL_TS
    if not supabase or not ADMIN_USER_ID:
        return
    now_mono = time.monotonic()
    if _LAST_BREAKING_POLL_TS and (now_mono - _LAST_BREAKING_POLL_TS) < 600.0:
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
        if tavily_client:
            try:
                tavily_extra = _search_bucket_rich(
                    f"{title} football breaking transfer injury news details",
                    EXTRA_SPORTS_DOMAINS,
                    time_range="day",
                    max_results=3,
                    label="Breaking-Verify",
                    snippet_len=500,
                    search_depth="basic",
                    topic_type="news",
                )
            except Exception:
                pass

        bundle = {
            "date": _now_mm_dt().strftime("%Y-%m-%d"),
            "today_mm": _now_mm_dt().strftime("%Y-%m-%d"),
            "tomorrow_mm": (_now_mm_dt() + timedelta(days=1)).strftime("%Y-%m-%d"),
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
            closing_block = "ဒီသတင်းက အသင်းနဲ့ ပြိုင်ပွဲအပေါ် ဘယ်လောက်အထိ သက်ရောက်မှု ရှိနိုင်လဲ။\nသဘောကျတယ်ဆို ဒီ page ကို Like and Follow လုပ်သွားကြဦးနော် — သင်ဇာ"
            if "Like and Follow" not in body_txt:
                body_txt = f"{body_txt}\n\n{closing_block}".strip()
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

            notify_token = MAIN_BOT_TOKEN or SPORTS_BOT_TOKEN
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


def _poll_tracked_live_matches():

    global _LAST_LIVE_POLL_TS
    if not supabase or not FB_PAGE_ID or not FB_PAGE_ACCESS_TOKEN:
        return
    if not FOOTBALL_DATA_API_TOKEN and not tavily_client:
        return
    now_mono = time.monotonic()
    if now_mono - _LAST_LIVE_POLL_TS < 90.0:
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

            tavily_snap = _collect_live_match_snapshot(topic_lbl) if tavily_client else ""
            combined_snap = "\n\n".join([x for x in (fd_summary, tavily_snap) if x]).strip()
            if not combined_snap:
                continue

            new_msg, gen_sig, gen_fin = _build_live_update_message(topic_lbl, combined_snap, prev_msg=prev_msg)
            if not new_msg:
                continue

            new_sig = fd_sig or gen_sig
            # Only mark match finished if football-data explicitly reports FINISHED/AWARDED/COMPLETED
            # or if there is no football-data match and no active live minute is present
            has_active_fd = bool(fd_sig and not fd_fin)
            is_fin = bool(fd_fin or (not has_active_fd and gen_fin and not re.search(r"\b\d{1,3}'\b", combined_snap)))
            changed = bool(new_sig and new_sig != prev_sig) or (new_msg.strip() != prev_msg.strip())
            if changed:
                r = requests.post(
                    f"https://graph.facebook.com/v21.0/{fb_post_id}",
                    data={"message": new_msg, "access_token": FB_PAGE_ACCESS_TOKEN},
                    timeout=20,
                )
                if r.status_code == 200:
                    supabase.table("sports_live_posts").update({
                        "last_message": new_msg,
                        "last_signature": new_sig,
                        "is_tracking": (not is_fin),
                        "last_checked_at": now_mm.isoformat(),
                        "updated_at": now_mm.isoformat(),
                    }).eq("match_key", m_key).execute()

                    notify_token = MAIN_BOT_TOKEN or SPORTS_BOT_TOKEN
                    if notify_token and ADMIN_USER_ID:
                        status_txt = " (FT - Auto-tracking completed)" if is_fin else " (Auto-updated on FB)"
                        _send_telegram_text(notify_token, ADMIN_USER_ID, f"🔄 Live Update{status_txt}: {topic_lbl}\n\n{new_msg}")
            else:
                supabase.table("sports_live_posts").update({
                    "last_checked_at": now_mm.isoformat(),
                }).eq("match_key", m_key).execute()
        except Exception as e_item:
            print(f"[sports_worker] Live poll error ({topic_lbl}): {e_item}", flush=True)


_LAST_DAILY_RESULTS_DATE = ""
_LAST_PREMATCH_ODDS_CACHE_KEY = ""


def _poll_prematch_odds_cache():
    global _LAST_PREMATCH_ODDS_CACHE_KEY
    if not supabase:
        return
    now_mm = _now_mm_dt()
    if now_mm.hour < 15:
        return
    slot_key = f"{now_mm.strftime('%Y-%m-%d')}-{now_mm.hour // 3}"
    if _LAST_PREMATCH_ODDS_CACHE_KEY == slot_key:
        return
    _LAST_PREMATCH_ODDS_CACHE_KEY = slot_key
    cur_d = now_mm.strftime("%Y-%m-%d")
    tom_d = (now_mm + timedelta(days=1)).strftime("%Y-%m-%d")
    for d_str in (cur_d, tom_d):
        blob = _fetch_tipsomatic_day_odds(d_str, league_hint="European Football")
        if blob:
            saved = _cache_prematch_odds(d_str, blob, competition="European Football", source="evening_precache")
            if saved:
                print(f"[sports_worker] Pre-cached {saved} odds rows for {d_str}", flush=True)


def _poll_daily_results_odds():
    global _LAST_DAILY_RESULTS_DATE
    if not supabase or not ADMIN_USER_ID:
        return
    now_mm = _now_mm_dt()
    if now_mm.hour != 7 or now_mm.minute >= 15:
        return
    today_key = now_mm.strftime("%Y-%m-%d")
    if _LAST_DAILY_RESULTS_DATE == today_key:
        return

    try:
        existing = (
            supabase.table("sports_media_jobs")
            .select("id, status")
            .eq("job_type", "results_odds")
            .gte("created_at", f"{today_key}T00:00:00")
            .limit(5)
            .execute()
        )
        if existing.data:
            _LAST_DAILY_RESULTS_DATE = today_key
            return

        yest_str = (now_mm - timedelta(days=1)).strftime("%Y-%m-%d")
        topic_txt = f"Premier League La Liga Serie A Bundesliga Ligue 1 Champions League Europa League Conference League domestic cup results {yest_str}"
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
        print(f"[sports_worker] Enqueued daily 07:00 MMT results_odds job for {today_key}", flush=True)
    except Exception as e:
        print(f"[sports_worker] Daily results_odds enqueue error: {e}", flush=True)


async def _worker_loop():
    print("[sports_worker] Loop started.", flush=True)
    while True:
        try:
            if supabase:
                await asyncio.to_thread(_process_due_scheduled_jobs)
                await asyncio.to_thread(_poll_prematch_odds_cache)
                await asyncio.to_thread(_poll_daily_results_odds)
                await asyncio.to_thread(_poll_tracked_live_matches)
                await asyncio.to_thread(_poll_breaking_news)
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
































































