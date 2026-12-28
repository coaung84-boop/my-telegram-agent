import os
import re
import time
import hashlib
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

import requests
from supabase import create_client
from tavily import TavilyClient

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

TAVILY_API_KEYS: list[str] = []
for _env_k in (
    "SPORTS_TAVILY_API_KEY",
    "SPORTS_TAVILY_API_KEY_2",
    "SPORTS_TAVILY_API_KEYS",
    "TAVILY_API_KEY",
    "TAVILY_API_KEY_2",
    "TAVILY_API_KEYS",
):
    _raw_v = (os.getenv(_env_k) or "").strip()
    if not _raw_v:
        continue
    for _part in _raw_v.split(","):
        _item = _part.strip()
        if _item and _item not in TAVILY_API_KEYS:
            TAVILY_API_KEYS.append(_item)

TAVILY_API_KEY = TAVILY_API_KEYS[0] if TAVILY_API_KEYS else ""
_BAD_TAVILY_KEYS: dict[str, float] = {}
THENEWSAPI_TOKEN = (
    os.getenv("THENEWSAPI_TOKEN", "").strip()
    or os.getenv("THE_NEWS_API_TOKEN", "").strip()
)
NEWSDATA_API_KEY = (
    os.getenv("NEWSDATA_API_KEY", "").strip()
    or os.getenv("NEWSDATA_IO_API_KEY", "").strip()
)
_LAST_NEWS_IMAGE_URL = ""


def _get_last_news_image_url() -> str:
    return (_LAST_NEWS_IMAGE_URL or "").strip()


def _fetch_newsdata_io_articles(query: str, max_results: int = 6) -> list[dict]:
    global _LAST_NEWS_IMAGE_URL
    if not NEWSDATA_API_KEY:
        return []
    q_clean = re.sub(r"\s+", " ", (query or "football").strip())[:180]
    try:
        r = requests.get(
            "https://newsdata.io/api/1/latest",
            params={
                "apikey": NEWSDATA_API_KEY,
                "q": q_clean,
                "category": "sports",
                "language": "en",
            },
            timeout=15,
        )
        if r.status_code != 200:
            print(f"[sports_worker] NewsData.io HTTP {r.status_code}: {(r.text or '')[:160]}", flush=True)
            return []
        data = r.json() if r.content else {}
        items = data.get("results") if isinstance(data, dict) else []
        if not isinstance(items, list):
            return []
        out: list[dict] = []
        for it in items[:max_results]:
            if not isinstance(it, dict):
                continue
            img_u = (it.get("image_url") or "").strip()
            if img_u.startswith("http") and not _LAST_NEWS_IMAGE_URL:
                _LAST_NEWS_IMAGE_URL = img_u
            out.append(
                {
                    "title": (it.get("title") or "").strip(),
                    "description": (it.get("description") or it.get("content") or "").strip(),
                    "url": (it.get("link") or "").strip(),
                    "image_url": img_u,
                    "source_id": (it.get("source_id") or "newsdata.io").strip(),
                    "pubDate": (it.get("pubDate") or "").strip(),
                }
            )
        return out
    except Exception as e:
        print(f"[sports_worker] NewsData.io error: {type(e).__name__}: {str(e)[:150]}", flush=True)
        return []

GEMINI_KEYS = [
    k.strip()
    for k in [
        os.getenv("SPORTS_GEMINI_API_KEY", ""),
        os.getenv("SPORTS_GEMINI_API_KEY_2", ""),
    ]
    if k and k.strip()
]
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


def tavily_search_with_fallback(**kwargs) -> dict:
    if not TAVILY_API_KEYS:
        raise RuntimeError("No Tavily API key configured")

    now_m = time.monotonic()
    active_keys = [k for k in TAVILY_API_KEYS if _BAD_TAVILY_KEYS.get(k, 0.0) <= now_m]
    if not active_keys:
        _BAD_TAVILY_KEYS.clear()
        active_keys = list(TAVILY_API_KEYS)

    last_err = None
    for idx, api_k in enumerate(active_keys, start=1):
        try:
            client_k = TavilyClient(api_key=api_k) if api_k != TAVILY_API_KEY or not tavily_client else tavily_client
            return client_k.search(**kwargs)
        except Exception as e:
            last_err = e
            err_low = str(e).lower()
            is_quota_or_auth = any(
                w in err_low
                for w in (
                    "quota",
                    "limit",
                    "exceed",
                    "credit",
                    "429",
                    "432",
                    "433",
                    "401",
                    "403",
                    "unauthorized",
                    "invalid",
                )
            )
            if is_quota_or_auth:
                _BAD_TAVILY_KEYS[api_k] = time.monotonic() + 3600.0
            print(
                f"[tavily] Key #{idx}/{len(active_keys)} failed ({type(e).__name__}: {str(e)[:140]}), trying next={'yes' if idx < len(active_keys) else 'no'}",
                flush=True,
            )
            if idx < len(active_keys):
                continue
            raise

    raise last_err or RuntimeError("Tavily search failed")

def _now_mm_dt() -> datetime:
    return datetime.now(MM_TZ)


def _get_mm_date_context() -> dict:
    now_mm = _now_mm_dt()
    yest_mm = now_mm - timedelta(days=1)
    tom_mm = now_mm + timedelta(days=1)
    yest_date = yest_mm.strftime("%Y-%m-%d")
    cur_date = now_mm.strftime("%Y-%m-%d")
    tom_date = tom_mm.strftime("%Y-%m-%d")
    return {
        "now_mm": now_mm,
        "today_mm": cur_date,
        "yesterday_mm": yest_date,
        "tomorrow_mm": tom_date,
        "today_eng": now_mm.strftime("%B %d %Y"),
        "yesterday_eng": yest_mm.strftime("%B %d %Y"),
        "tomorrow_eng": tom_mm.strftime("%B %d %Y"),
        "today_weekday_en": now_mm.strftime("%A"),
        "tomorrow_weekday_en": tom_mm.strftime("%A"),
        "today_weekday_mm": MYANMAR_WEEKDAYS[now_mm.weekday()],
        "yesterday_weekday_mm": MYANMAR_WEEKDAYS[yest_mm.weekday()],
        "now_mm_str": now_mm.strftime(f"%Y-%m-%d ({MYANMAR_WEEKDAYS[now_mm.weekday()]}) %H:%M MMT (+06:30)"),
        "results_window_mmt": f"{yest_date} 15:00 MMT to {cur_date} 06:30 MMT",
    }


def _parse_item_dt_mm(pub_raw: str) -> datetime | None:
    s = (pub_raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.replace(tzinfo=MM_TZ) if dt.tzinfo is None else dt.astimezone(MM_TZ)
    except Exception:
        pass
    try:
        dt = parsedate_to_datetime(s)
        return dt.replace(tzinfo=MM_TZ) if dt.tzinfo is None else dt.astimezone(MM_TZ)
    except Exception:
        return None


def _is_recent_breaking_item(item: dict, max_hours: float = 48.0) -> bool:
    pub_raw = (item.get("published_at") or "").strip()
    dt_mm = _parse_item_dt_mm(pub_raw)
    if not dt_mm:
        return True
    age_hours = (_now_mm_dt() - dt_mm).total_seconds() / 3600.0
    if age_hours < -6.0:
        return False
    return age_hours <= max_hours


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


def _fetch_tipsomatic_day_results_and_odds(date_str: str, league_hint: str = "") -> str:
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

        html_clean = re.sub(r"<script.*?>.*?</script>|<style.*?>.*?</style>", " ", r.text, flags=re.S | re.I)
        blocks = re.findall(r"<(?:tr|li|article|div)[^>]*>.*?</(?:tr|li|article|div)>", html_clean, flags=re.S | re.I)
        candidates = blocks if blocks else [html_clean]

        entries = []
        seen = set()
        for blk in candidates:
            plain = re.sub(r"<[^>]+>", " ", blk)
            plain = re.sub(r"\s+", " ", plain).strip()
            if not plain or len(plain) > 400:
                continue
            m = re.search(
                r"\b([A-Za-z][A-Za-z0-9 .'\-&/]{1,28}?)\s+(\d{1,2})\s*[-–]\s*(\d{1,2})\s+([A-Za-z][A-Za-z0-9 .'\-&/]{1,28}?)\b",
                plain,
            )
            if not m:
                continue
            h_team = m.group(1).strip()
            g_h = m.group(2).strip()
            g_a = m.group(3).strip()
            a_team = m.group(4).strip()
            if h_team.lower() == a_team.lower():
                continue
            tail = plain[m.end():]
            odds_m = re.search(r"\b(\d+\.\d{2})\s+(\d+\.\d{2})\s+(\d+\.\d{2})\b", tail)
            odds_part = f" | Odds: {odds_m.group(1)} / {odds_m.group(2)} / {odds_m.group(3)}" if odds_m else ""
            key = f"{h_team.lower()}|{a_team.lower()}"
            if key in seen:
                continue
            seen.add(key)
            entries.append(f"• {h_team} {g_h} - {g_a} {a_team}{odds_part}")

        if not entries:
            return ""

        prefix = f"[Tipsomatic-{date_str}" + (f" | {league_hint}" if league_hint else "") + "]:\n"
        return (prefix + "\n".join(entries[:35])).strip()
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
            r"(?:^|(?<=\s))([A-Za-z0-9 .'\-&/]{2,28}?)\s+(?:(\d{1,2}:\d{2})\s+)?([A-Za-z0-9 .'\-&/]{2,28}?)\s+(\d+\.\d{1,2})\s+(\d+\.\d{1,2})\s+(\d+\.\d{1,2})(?=\s|$)",
            txt,
        ):
            h_team = re.sub(r"^.*?(\b[A-Z][A-Za-z0-9 .'\-&/]{1,26})$", r"\1", m.group(1)).strip()
            ko_time = (m.group(2) or "").strip()
            a_team = m.group(3).strip()
            o1, ox, o2 = m.group(4), m.group(5), m.group(6)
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
                ko_lbl = f" [{ko_time}]" if ko_time else ""
                pairs.append(f"{h_team} vs {a_team}{ko_lbl}: 1={o1}, X={ox}, 2={o2}")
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
    if not TAVILY_API_KEYS or not domains:
        return ""
    try:
        res = tavily_search_with_fallback(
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
    h_words = sorted(_token_words(home_team))
    a_words = sorted(_token_words(away_team))
    h = "_".join(h_words) if h_words else re.sub(r"[^a-z0-9]+", "_", (home_team or "").lower()).strip("_")
    a = "_".join(a_words) if a_words else re.sub(r"[^a-z0-9]+", "_", (away_team or "").lower()).strip("_")
    return f"{h}_vs_{a}".strip("_")


def _lock_finished_prematch_odds(match_date: str, finished_results: list[dict]) -> int:
    if not supabase or not match_date or not finished_results:
        return 0
    locked = 0
    now_iso = _now_mm_dt().isoformat()
    for item in finished_results:
        m_key = (item.get("match_key") or "").strip()
        ft_score = (item.get("ft_score") or "").strip()
        if not m_key or not ft_score:
            continue
        try:
            existing = (
                supabase.table("sports_prematch_odds")
                .select("match_key, is_finished, ft_score")
                .eq("match_date", match_date)
                .eq("match_key", m_key)
                .limit(1)
                .execute()
            )
            if existing.data and existing.data[0].get("is_finished"):
                continue
            supabase.table("sports_prematch_odds").update({
                "ft_score": ft_score,
                "is_finished": True,
                "locked_at": now_iso,
                "updated_at": now_iso,
            }).eq("match_date", match_date).eq("match_key", m_key).execute()
            locked += 1
        except Exception as e:
            print(f"[sports_worker] Lock warning ({match_date} {m_key}): {e}", flush=True)
    return locked

def _parse_kickoff_to_mmt(text_line: str, fallback_date: str, src_offset_hours: int = 0) -> str | None:
    if not text_line:
        return None
    m_mmt = re.search(r"\b(\d{4}-\d{2}-\d{2})\s+([01]?\d|2[0-3]):([0-5]\d)\s*MMT\b", text_line)
    if m_mmt:
        try:
            dt = datetime.strptime(
                f"{m_mmt.group(1)} {int(m_mmt.group(2)):02d}:{m_mmt.group(3)}",
                "%Y-%m-%d %H:%M",
            ).replace(tzinfo=MM_TZ)
            return dt.isoformat()
        except ValueError:
            pass
    m_hm = re.search(r"\[([01]?\d|2[0-3]):([0-5]\d)\]|\b([01]?\d|2[0-3]):([0-5]\d)\b", text_line)
    if m_hm:
        hh = int(m_hm.group(1) or m_hm.group(3))
        mm = int(m_hm.group(2) or m_hm.group(4))
        src_tz = timezone(timedelta(hours=src_offset_hours))
        try:
            dt = datetime.strptime(f"{fallback_date} {hh:02d}:{mm:02d}", "%Y-%m-%d %H:%M").replace(tzinfo=src_tz)
            return dt.astimezone(MM_TZ).isoformat()
        except ValueError:
            pass
    return None


def _is_match_started_mmt(kickoff_mmt_raw: str | None, now_mm: datetime | None = None) -> bool:
    if not kickoff_mmt_raw:
        return False
    now_ref = now_mm or _now_mm_dt()
    try:
        dt = datetime.fromisoformat(str(kickoff_mmt_raw).replace("Z", "+00:00"))
        dt_mm = dt.replace(tzinfo=MM_TZ) if dt.tzinfo is None else dt.astimezone(MM_TZ)
        return dt_mm <= now_ref
    except Exception:
        return False


def _cache_prematch_odds(
    match_date: str,
    text_blob: str,
    competition: str = "",
    source: str = "tipsomatic",
    preserve_existing: bool = True,
    src_offset_hours: int = 0,
) -> int:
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
        kickoff_iso = _parse_kickoff_to_mmt(ln, match_date, src_offset_hours=src_offset_hours)
        row = {
            "match_date": match_date,
            "match_key": m_key[:120],
            "competition": (competition or "")[:120],
            "home_team": home_t[:80],
            "away_team": away_t[:80],
            "odds_1": o1,
            "odds_x": ox,
            "odds_2": o2,
            "kickoff_mmt": kickoff_iso,
            "raw_odds_text": f"{home_t} vs {away_t}: {o1} / {ox} / {o2}".strip(": ")[:240],
            "source": source,
            "updated_at": now_iso,
        }
        try:
            existing = (
                supabase.table("sports_prematch_odds")
                .select("match_key, is_finished, ft_score, kickoff_mmt, odds_1, odds_x, odds_2")
                .eq("match_date", match_date)
                .eq("match_key", row["match_key"])
                .limit(1)
                .execute()
            )
            if existing.data:
                ex_row = existing.data[0]
                ex_kickoff = ex_row.get("kickoff_mmt") or kickoff_iso
                if ex_row.get("is_finished") or (ex_row.get("ft_score") or "").strip() or _is_match_started_mmt(ex_kickoff):
                    continue
                if preserve_existing and ex_row.get("odds_1") and ex_row.get("odds_x") and ex_row.get("odds_2"):
                    continue
            row["is_finished"] = False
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


def _get_prediction_mmt_window(topic: str, now_mm: datetime) -> dict:
    t_low = (topic or "").lower()
    m_date = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", t_low)
    if m_date:
        base_mm = datetime.strptime(m_date.group(1), "%Y-%m-%d").replace(tzinfo=MM_TZ)
        label = "custom_date"
    elif "tomorrow" in t_low:
        base_mm = now_mm + timedelta(days=1)
        label = "tomorrow_night_to_next_morning"
    else:
        base_mm = now_mm
        label = "today_night_to_tomorrow_morning"

    start_mm = base_mm.replace(hour=18, minute=0, second=0, microsecond=0)
    end_mm = (base_mm + timedelta(days=1)).replace(hour=7, minute=0, second=0, microsecond=0)
    d0 = base_mm.strftime("%Y-%m-%d")
    d1 = (base_mm + timedelta(days=1)).strftime("%Y-%m-%d")
    return {
        "label": label,
        "base_date": d0,
        "next_date": d1,
        "start_mm": start_mm,
        "end_mm": end_mm,
        "window_str": f"{d0} 18:00 MMT -> {d1} 07:00 MMT",
        "source_dates": [d0, d1],
    }


def _tag_lines_with_mmt_kickoff(text: str, fallback_date: str, src_offset_hours: int = 0) -> str:
    if not text:
        return text
    src_tz = timezone(timedelta(hours=src_offset_hours))
    now_mm = _now_mm_dt()
    future_lines, past_lines, plain_lines = [], [], []
    expanded = []
    for raw_line in text.splitlines():
        s = raw_line.strip()
        if not s:
            continue
        if " | " in s and " vs " in s:
            for part in s.split(" | "):
                p = part.strip()
                if p:
                    expanded.append(p)
        else:
            expanded.append(s)

    for line in expanded:
        ln = re.sub(r"\bMMT\s*-\s*(\d{4}-\d{2}-\d{2})\|\s*", r"MMT - \1 ", line.strip())
        if not ln:
            continue
        m_existing = re.search(r"\[MMT\s*-\s*(\d{4}-\d{2}-\d{2})\s+([01]?\d|2[0-3]):([0-5]\d)\]", ln)
        if m_existing:
            try:
                mm_dt = datetime.strptime(
                    f"{m_existing.group(1)} {int(m_existing.group(2)):02d}:{m_existing.group(3)}",
                    "%Y-%m-%d %H:%M",
                ).replace(tzinfo=MM_TZ)
                (future_lines if mm_dt >= now_mm - timedelta(minutes=30) else past_lines).append((mm_dt, ln))
                continue
            except ValueError:
                pass
        m_iso = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", ln)
        m_hm = re.search(r"\[([01]?\d|2[0-3]):([0-5]\d)\]|\b([01]?\d|2[0-3]):([0-5]\d)\b", ln)
        if m_hm and (" vs " in ln.lower() or "odds" in ln.lower() or "1=" in ln.lower()):
            hh = int(m_hm.group(1) or m_hm.group(3))
            mm = int(m_hm.group(2) or m_hm.group(4))
            base_d_str = m_iso.group(1) if m_iso else fallback_date
            try:
                src_dt = datetime.strptime(f"{base_d_str} {hh:02d}:{mm:02d}", "%Y-%m-%d %H:%M").replace(tzinfo=src_tz)
                mm_dt = src_dt.astimezone(MM_TZ)
                tag = f"[MMT - {mm_dt.strftime('%Y-%m-%d %H:%M')}]"
                ln_clean = re.sub(r"\s*\[[01]?\d|2[0-3]:[0-5]\d\]", "", ln).strip()
                ln_tagged = ln_clean if tag in ln_clean else f"{tag} {ln_clean}"
                (future_lines if mm_dt >= now_mm - timedelta(minutes=30) else past_lines).append((mm_dt, ln_tagged))
                continue
            except ValueError:
                pass
        plain_lines.append(ln)
    future_lines.sort(key=lambda x: x[0])
    past_lines.sort(key=lambda x: x[0], reverse=True)
    return "\n".join([x[1] for x in (future_lines + past_lines)] + plain_lines)

def _collect_sports_bundle(topic: str, mode: str = "general") -> dict:
    now_mm = _now_mm_dt()
    yest_mm = now_mm - timedelta(days=1)
    tom_mm = now_mm + timedelta(days=1)
    yest_date = yest_mm.strftime("%Y-%m-%d")
    cur_date = now_mm.strftime("%Y-%m-%d")
    tom_date = tom_mm.strftime("%Y-%m-%d")
    cur_weekday_en = now_mm.strftime("%A")
    tom_weekday_en = tom_mm.strftime("%A")
    cur_eng_date = now_mm.strftime("%B %d %Y")
    tom_eng_date = tom_mm.strftime("%B %d %Y")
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

    pred_win = _get_prediction_mmt_window(topic, now_mm) if mode_norm == "predictions" else None
    if mode_norm == "predictions":
        clean_topic = re.sub(r"\b(?:today|tomorrow|\d{4}-\d{2}-\d{2})\b", "", topic or "", flags=re.I).strip() or (topic or "")
        target_odds_date = pred_win["base_date"]
        target_weekday_en = now_mm.strftime("%A") if pred_win["label"] != "custom_date" else ""
        if pred_win["label"] == "tomorrow_night_to_next_morning":
            target_weekday_en = tom_weekday_en

        mm_search_dates = " ".join(dict.fromkeys(pred_win["source_dates"]))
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
        fb_date = pred_win["base_date"]
        cached_db_odds = _load_cached_prematch_odds(pred_win["source_dates"], limit=60) if supabase else ""
        ts_odds = _tag_lines_with_mmt_kickoff(ts_odds, fb_date, src_offset_hours=0)
        ts_h2h_stats = _tag_lines_with_mmt_kickoff(ts_h2h_stats, fb_date, src_offset_hours=0)
        ws_1 = _tag_lines_with_mmt_kickoff(ws_1, fb_date, src_offset_hours=0)
        ws_2 = _tag_lines_with_mmt_kickoff(ws_2, fb_date, src_offset_hours=0)
        cached_tagged = _tag_lines_with_mmt_kickoff(cached_db_odds, fb_date, src_offset_hours=0) if cached_db_odds else ""
        header_win = f"[Prediction-Window-MMT]: {pred_win['window_str']} (Dates: {', '.join(pred_win['source_dates'])})"
        livescore_txt = "\n".join([x for x in (header_win, ts_odds, cached_tagged, ts_h2h_stats, ws_news, ws_1, ws_2) if x])
        extra_txt = ""
    elif mode_norm == "results_odds":
        yest_eng_date = yest_mm.strftime("%B %d %Y")
        window_label = f"{yest_date} 18:00 MMT to {cur_date} 07:00 MMT"
        ts_yest_odds = _fetch_tipsomatic_day_results_and_odds(yest_date, league_hint=topic)
        ts_cur_odds = _fetch_tipsomatic_day_results_and_odds(cur_date, league_hint=topic)
        ts_search = ""
        if not ts_yest_odds and not ts_cur_odds:
            ts_search = _search_bucket_rich(
                f"{topic} {yest_date} {cur_date} {yest_eng_date} {cur_eng_date} 1 X 2 odds results",
                ["tipsomatic.com"],
                "week",
                6,
                "Tipsomatic-ResultsOdds",
                1200,
                search_depth="basic",
                topic_type="general",
                inspect_odds_pages=False,
            )
        fd_events_txt = _collect_finished_fd_events_for_window(yest_date, cur_date) if FOOTBALL_DATA_API_TOKEN else ""
        supp_lines: list[str] = []
        if not fd_events_txt:
            for it in _fetch_rss_breaking_items(limit_per_feed=10):
                if not _is_recent_breaking_item(it, max_hours=36.0):
                    continue
                blob_it = f"{it.get('title', '')} {it.get('summary', '')}"
                if re.search(r"\b[A-Za-z][A-Za-z0-9 .'\-]{1,25}\s+\d{1,2}\s*[-–]\s*\d{1,2}\s+[A-Za-z][A-Za-z0-9 .'\-]{1,25}\b", blob_it):
                    supp_lines.append(f"• {it.get('title', '').strip()} [{it.get('source', 'RSS')}]")
            if not supp_lines and (THENEWSAPI_TOKEN or NEWSDATA_API_KEY):
                for art in _fetch_newsdata_io_articles(f"{topic} full time results {yest_date}", max_results=6):
                    blob_a = f"{art.get('title', '')} {art.get('description', '')}"
                    if re.search(r"\b[A-Za-z][A-Za-z0-9 .'\-]{1,25}\s+\d{1,2}\s*[-–]\s*\d{1,2}\s+[A-Za-z][A-Za-z0-9 .'\-]{1,25}\b", blob_a):
                        supp_lines.append(f"• {art.get('title', '').strip()} [NewsData]")
        filtered_supp = "\n".join(dict.fromkeys(supp_lines))[:2500]

        ts_result_lines: list[str] = []
        ts_seen: set[str] = set()
        finished_to_lock: list[dict] = []
        for raw_ts_ln in (ts_yest_odds or "").splitlines():
            s_ts = raw_ts_ln.strip()
            m_ts = re.match(
                r"^[•\-]\s*([A-Za-z0-9 .'\-&/]{2,35}?)\s+(\d{1,2})\s*[-–:]\s*(\d{1,2})\s+([A-Za-z0-9 .'\-&/]{2,35}?)(?:\s*\|\s*Odds:\s*([0-9. /]+))?$",
                s_ts,
            )
            if not m_ts:
                continue
            h_t, gh_t, ga_t, a_t, odds_t = (
                m_ts.group(1).strip(),
                m_ts.group(2),
                m_ts.group(3),
                m_ts.group(4).strip(),
                (m_ts.group(5) or "").strip(),
            )
            k_ts = f"{h_t.lower()}|{gh_t}-{ga_t}|{a_t.lower()}"
            if k_ts in ts_seen:
                continue
            ts_seen.add(k_ts)
            entry_ts = f"• {h_t} {gh_t} - {ga_t} {a_t}"
            if odds_t:
                entry_ts += f"\n- ပေါက်ဈေး: {odds_t}"
            ts_result_lines.append(entry_ts)
            norm_key = _normalize_odds_match_key(h_t, a_t)
            if norm_key:
                finished_to_lock.append({
                    "match_key": norm_key,
                    "ft_score": f"{gh_t}-{ga_t}",
                })

        if finished_to_lock and supabase:
            locked_cnt = _lock_finished_prematch_odds(yest_date, finished_to_lock)
            if locked_cnt:
                print(f"[sports_worker] Locked {locked_cnt} finished odds rows for {yest_date}", flush=True)
        cached_pre_blob = ""
        if supabase:
            cached_pre_blob = _load_cached_prematch_odds([yest_date, cur_date], limit=60)
        ts_window_blob = "\n\n".join([x for x in (ts_yest_odds, ts_cur_odds) if x]).strip()
        ts_verified_block = "\n\n".join(ts_result_lines) if ts_result_lines else ts_window_blob
        if fd_events_txt:
            ls_res = (
                f"[Verified-Finished-Matches-In-MMT-Window ({window_label})]:\n"
                f"{fd_events_txt}"
            ).strip()
        elif ts_verified_block:
            ls_res = (
                f"[Verified-Finished-Matches-In-MMT-Window ({window_label})]:\n"
                f"{ts_verified_block}"
            ).strip()
        else:
            ls_res = (
                f"[Verified-Finished-Matches-In-MMT-Window ({window_label})]: None found.\n"
                f"[Supplementary-Goalscorer-Search-Reports-In-Window]:\n"
                f"{filtered_supp or 'None'}"
            ).strip()
        if ts_yest_odds and not finished_to_lock:
            _cache_prematch_odds(yest_date, ts_yest_odds, competition=topic, source="tipsomatic")
        cached_odds = cached_pre_blob
        ctx = _get_mm_date_context()
        date_guard_header = (
            f"[CURRENT_MMT_NOW]: {ctx['now_mm_str']}\n"
            f"[CURRENT_MMT_DATE]: {cur_date} ({ctx['today_weekday_mm']})\n"
            f"[YESTERDAY_MMT_DATE]: {yest_date} ({ctx['yesterday_weekday_mm']})\n"
            f"[ALLOWED_RESULTS_WINDOW_MMT]: {window_label}\n"
        )
        odds_parts = [x for x in (
            date_guard_header.strip(),
            f"[Target-Result-Window-MMT]: {window_label} (Yesterday: {yest_date} {MYANMAR_WEEKDAYS[yest_mm.weekday()]}, Today morning cutoff: {cur_date} 06:30 MMT)",
            f"[Tipsomatic-Direct-{yest_date}]: {ts_yest_odds}" if ts_yest_odds else "",
            f"[Cached-Prematch-Odds-{yest_date}]:\n{cached_odds}" if cached_odds else "",
            ts_search,
        ) if x]
        livescore_txt = "\n".join(odds_parts) or "Odds data မတွေ့ပါ။"
        extra_txt = f"{date_guard_header}\n{ls_res or 'Result data မတွေ့ပါ။'}".strip()
    else:
        ls_1 = _search_bucket_rich(q_ls, [LIVESCORE_DOMAIN], "week", 8, "LiveScore-Main", 1000, search_depth="basic")
        ls_2 = _search_bucket_rich(f"{topic} lineups injury h2h stats {cur_date}", [LIVESCORE_DOMAIN], "month", 6, "LiveScore-Context", 900, search_depth="basic")
        ls_3 = ""
        ls_4 = ""
        ls_5 = ""
        livescore_txt = "\n".join([x for x in (ls_1, ls_2) if x])

        ex_1 = _search_bucket_rich(q_ex, EXTRA_SPORTS_DOMAINS, "week", 6, f"Sports-{mode_norm.upper()}", 700, search_depth="basic")
        ex_2 = ""
        nd_fallback_lines = []
        if not THENEWSAPI_TOKEN or NEWSDATA_API_KEY:
            nd_arts = _fetch_newsdata_io_articles(topic, max_results=5)
            for idx_n, art in enumerate(nd_arts, start=1):
                t_n = (art.get("title") or "").strip()
                d_n = (art.get("description") or "").strip()
                u_n = (art.get("url") or "").strip()
                if t_n or d_n:
                    nd_fallback_lines.append(f"{idx_n}. [NewsData-{art.get('source_id') or 'io'}] {t_n}: {d_n[:500]} ({u_n})")
        nd_block = "\n".join(nd_fallback_lines)
        extra_txt = "\n".join([x for x in (ex_1, ex_2, nd_block) if x])
        if mode_norm in ("preview", "predictions"):
            _cache_prematch_odds(cur_date, f"{livescore_txt}\n{extra_txt}", competition=topic, source=f"bundle_{mode_norm}")
    return {
        "date": cur_date,
        "today_mm": cur_date,
        "yesterday_mm": yest_date,
        "tomorrow_mm": tom_date,
        "mode": mode_norm,
        "prediction_window": pred_win["window_str"] if pred_win else "",
        "prediction_dates": pred_win["source_dates"] if pred_win else [],
        "livescore": livescore_txt or "LiveScore data မတွေ့ပါ။",
        "extra": extra_txt or "အပို sports source data မတွေ့ပါ။",
    }

FB_PAGE_ID = os.getenv("FB_PAGE_ID", "").strip()
FB_PAGE_ACCESS_TOKEN = os.getenv("FB_PAGE_ACCESS_TOKEN", "").strip()
FOOTBALL_DATA_API_TOKEN = os.getenv("FOOTBALL_DATA_API_TOKEN", "").strip()

_FD_COMPETITION_CODES = [
    "PL", "BL1", "SA", "PD", "FL1", "CL", "DED", "PPL", "ELC",
    "FAC", "ELC_CUP", "CDR", "CIT", "DFB", "CDF",
]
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

        goal_lines = []
        for g in (data.get("goals") or []):
            scorer = ((g.get("scorer") or {}).get("name") or "").strip()
            assist = ((g.get("assist") or {}).get("name") or "").strip()
            minute = g.get("minute")
            inj = g.get("injuryTime")
            min_txt = f"{minute}+{inj}'" if (minute is not None and inj) else (f"{minute}'" if minute is not None else "")
            g_type = str(g.get("type") or "").upper()
            tag = " (OG)" if "OWN" in g_type else (" (PEN)" if "PENALTY" in g_type else "")
            assist_txt = f" ({assist})" if assist else ""
            if scorer and min_txt:
                goal_lines.append(f"- ⚽ {scorer} {min_txt}{tag}{assist_txt}".strip())

        card_lines = []
        for b in (data.get("bookings") or []):
            card = str(b.get("card") or "").upper()
            if "RED" in card:
                player = ((b.get("player") or {}).get("name") or "").strip()
                minute = b.get("minute")
                inj = b.get("injuryTime")
                min_txt = f"{minute}+{inj}'" if (minute is not None and inj) else (f"{minute}'" if minute is not None else "")
                if player and min_txt:
                    card_lines.append(f"- 🟥 {player} {min_txt}".strip())

        if h_ft is None and a_ft is None:
            return ""
        score_txt = f"• {h_name} {h_ft} - {a_ft} {a_name}"
        parts = [f"[{comp_name}] ({status})", score_txt] + goal_lines + card_lines
        return "\n".join(parts)
    except Exception:
        return ""


def _is_in_mmt_results_window(utc_raw: str, yest_date: str, cur_date: str) -> tuple[bool, str]:
    if not utc_raw:
        return False, ""
    try:
        dt_mm = datetime.fromisoformat(utc_raw.replace("Z", "+00:00")).astimezone(MM_TZ)
        d_str = dt_mm.strftime("%Y-%m-%d")
        in_win = (
            (d_str == yest_date and dt_mm.hour >= 18)
            or (d_str == cur_date and (dt_mm.hour < 7 or (dt_mm.hour == 7 and dt_mm.minute == 0)))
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
            lines.append(f"Kickoff: {mm_stamp}\n{detail}")
        if len(lines) >= 30:
            break
    return "\n\n".join(lines)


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

def _normalize_live_match_key(topic: str) -> str:
    clean = re.sub(r"\b\d{1,3}'|\b(?:goal|red card|yellow card|ht|half time|ft|full time|live)\b", " ", (topic or "").lower(), flags=re.I)
    clean = re.sub(r"[-–—|]+", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean[:120]


def _build_live_checkpoint_payload(match_data: dict, stage: str = "KO") -> dict:
    m = match_data or {}
    mid = m.get("id")
    h_name = ((m.get("homeTeam") or {}).get("name") or (m.get("homeTeam") or {}).get("shortName") or "Home").strip()
    a_name = ((m.get("awayTeam") or {}).get("name") or (m.get("awayTeam") or {}).get("shortName") or "Away").strip()
    comp = ((m.get("competition") or {}).get("name") or "Football").strip()
    sc = m.get("score") or {}
    ht = sc.get("halfTime") or {}
    ft = sc.get("fullTime") or {}
    h_ht, a_ht = ht.get("home"), ht.get("away")
    h_ft, a_ft = ft.get("home"), ft.get("away")
    detail_txt = _fetch_football_data_match_events(mid) if mid else ""
    goal_lines = [ln for ln in detail_txt.splitlines() if ln.strip().startswith("- ⚽") or ln.strip().startswith("- 🟥")]
    return {
        "match_id": mid,
        "stage": stage,
        "competition": comp,
        "home": h_name,
        "away": a_name,
        "ht_score": f"{h_ht}-{a_ht}" if (h_ht is not None and a_ht is not None) else "",
        "ft_score": f"{h_ft}-{a_ft}" if (h_ft is not None and a_ft is not None) else "",
        "events": goal_lines,
    }


def _format_live_checkpoint_fb_post(payload: dict, kickoff_mmt: str = "") -> str:
    p = payload or {}
    comp = p.get("competition") or "Football"
    home = p.get("home") or "Home"
    away = p.get("away") or "Away"
    stage = (p.get("stage") or "KO").upper()
    ht_s = p.get("ht_score") or "-"
    ft_s = p.get("ft_score") or "-"
    events = p.get("events") or []

    lines = [f"🔴 LIVE TRACKER | {comp}", f"{home} vs {away}"]
    if kickoff_mmt:
        lines.append(f"• ပွဲစချိန် (MMT): {kickoff_mmt}")
    if stage == "KO":
        lines.append("• အခြေအနေ: ပွဲစတင်ပါပြီ (KO)")
    elif stage == "HT":
        lines.append(f"• ပထမပိုင်းပြီးချိန် (HT): {home} {ht_s} {away}")
    else:
        lines.append(f"• ပထမပိုင်းပြီးချိန် (HT): {ht_s}")
        lines.append(f"• ပွဲပြီးချိန် (FT): {home} {ft_s} {away}")

    if events:
        lines.append("• ဂိုးနှင့် မှတ်တမ်းများ:")
        lines.extend(events[:12])
    return "\n".join(lines).strip()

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
    global _LAST_THE_NEWS_API_TS, _THE_NEWS_API_DAY_KEY, _THE_NEWS_API_DAY_COUNT, _LAST_NEWS_IMAGE_URL
    now_mm = _now_mm_dt()
    day_key = now_mm.strftime("%Y-%m-%d")
    if _THE_NEWS_API_DAY_KEY != day_key:
        _THE_NEWS_API_DAY_KEY = day_key
        _THE_NEWS_API_DAY_COUNT = 0

    if _THE_NEWS_API_DAY_COUNT >= _THE_NEWS_API_MAX_DAILY:
        nd_rows = _fetch_newsdata_io_articles(query, max_results=10)
        return [
            {
                "source": f"NewsData:{r.get('source_id') or 'newsdata.io'}",
                "title": r.get("title") or "",
                "link": r.get("url") or "",
                "summary": re.sub(r"\s+", " ", r.get("description") or "")[:400],
                "published_at": r.get("pubDate") or "",
            }
            for r in nd_rows
            if r.get("title")
        ]

    now_mono = time.monotonic()
    if _LAST_THE_NEWS_API_TS and (now_mono - _LAST_THE_NEWS_API_TS) < 2700.0:
        return []

    _LAST_THE_NEWS_API_TS = now_mono
    _THE_NEWS_API_DAY_COUNT += 1

    if not THENEWSAPI_TOKEN:
        nd_rows = _fetch_newsdata_io_articles(query, max_results=10)
        return [
            {
                "source": f"NewsData:{r.get('source_id') or 'newsdata.io'}",
                "title": r.get("title") or "",
                "link": r.get("url") or "",
                "summary": re.sub(r"\s+", " ", r.get("description") or "")[:400],
                "published_at": r.get("pubDate") or "",
            }
            for r in nd_rows
            if r.get("title")
        ]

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
            nd_rows = _fetch_newsdata_io_articles(query, max_results=10)
            return [
                {
                    "source": f"NewsData:{x.get('source_id') or 'newsdata.io'}",
                    "title": x.get("title") or "",
                    "link": x.get("url") or "",
                    "summary": re.sub(r"\s+", " ", x.get("description") or "")[:400],
                    "published_at": x.get("pubDate") or "",
                }
                for x in nd_rows
                if x.get("title")
            ]
        payload = r.json() if r.text else {}
        rows = payload.get("data") or []
        out: list[dict] = []
        for row in rows[:10]:
            title = (row.get("title") or "").strip()
            link = (row.get("url") or "").strip()
            desc = (row.get("description") or row.get("snippet") or "").strip()
            src_lbl = (row.get("source") or "TheNewsAPI").strip()
            pub = (row.get("published_at") or "").strip()
            img_u = (row.get("image_url") or "").strip()
            if img_u.startswith("http") and not _LAST_NEWS_IMAGE_URL:
                _LAST_NEWS_IMAGE_URL = img_u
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
        nd_rows = _fetch_newsdata_io_articles(query, max_results=10)
        return [
            {
                "source": f"NewsData:{x.get('source_id') or 'newsdata.io'}",
                "title": x.get("title") or "",
                "link": x.get("url") or "",
                "summary": re.sub(r"\s+", " ", x.get("description") or "")[:400],
                "published_at": x.get("pubDate") or "",
            }
            for x in nd_rows
            if x.get("title")
        ]

def _is_breaking_candidate(item: dict) -> bool:
    if not _is_recent_breaking_item(item, max_hours=48.0):
        return False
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


















































































def _load_tracked_prematch_odds_rows(match_dates: list[str], limit: int = 80) -> list[dict]:
    if not supabase or not match_dates:
        return []
    out: list[dict] = []
    seen = set()
    for d in match_dates:
        if not d:
            continue
        try:
            res = (
                supabase.table("sports_prematch_odds")
                .select("match_date, match_key, competition, home_team, away_team, odds_1, odds_x, odds_2, kickoff_mmt, ft_score, is_finished")
                .eq("match_date", d)
                .limit(limit)
                .execute()
            )
            for r in (res.data or []):
                k = f"{r.get('match_date')}|{r.get('match_key')}"
                if k not in seen:
                    seen.add(k)
                    out.append(r)
        except Exception:
            pass
    return out










