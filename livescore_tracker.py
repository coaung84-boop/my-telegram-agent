import re
import time
from datetime import datetime
from tavily import TavilyClient

from config import (
    MM_TZ,
    MYANMAR_WEEKDAYS,
    TAVILY_API_KEY,
    LIVESCORE_DOMAIN,
    LIVESCORE_CACHE_TTL_SECONDS,
)
from ai_engine import call_ai_with_3tier_fallback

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

_ls_tavily = TavilyClient(api_key=TAVILY_API_KEY) if TAVILY_API_KEY else None
_LIVESCORE_CACHE: dict[str, tuple[float, str]] = {}


def _now_mmt_dt() -> datetime:
    return datetime.now(MM_TZ)


def _now_mmt_str() -> str:
    now_mm = _now_mmt_dt()
    return now_mm.strftime(f"%Y-%m-%d ({MYANMAR_WEEKDAYS[now_mm.weekday()]}) %H:%M MMT (+06:30)")


def _get_cached(key: str) -> str | None:
    item = _LIVESCORE_CACHE.get(key)
    if not item:
        return None
    ts, val = item
    if time.time() - ts <= LIVESCORE_CACHE_TTL_SECONDS:
        return val
    _LIVESCORE_CACHE.pop(key, None)
    return None


def _set_cached(key: str, val: str) -> None:
    _LIVESCORE_CACHE[key] = (time.time(), val)


def _clean_query(raw_query: str) -> str:
    q = re.sub(r"^/livescore\b", "", raw_query or "", flags=re.IGNORECASE).strip()
    q = re.sub(r"\blivescore\b|လိုက်စကော", " ", q, flags=re.IGNORECASE)
    q = re.sub(r"\s+", " ", q).strip()
    return q or "football scores fixtures"


def _search_bucket(
    query: str,
    domains: list[str],
    time_range: str = "week",
    max_results: int = 5,
    label: str = "Source",
) -> str:
    if not _ls_tavily or not domains:
        return ""
    try:
        res = _ls_tavily.search(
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
                lines.append(f"{idx}. [{label}] {title}: {content[:340]} ({url})")
        return "\n".join(lines)
    except Exception as e:
        print(f"Sports Tavily error ({label}/{time_range}): {e}")
        return ""


def fetch_livescore_and_fallback_sports(topic_query: str) -> dict[str, str]:
    """Current date ကို အခြေခံ၍ LiveScore မှ ဦးစားပေးယူပြီး မလုံလောက်ပါက အခြား sports site များမှ စုဆောင်းသည်။"""
    cur_date = _now_mmt_dt().strftime("%Y-%m-%d")
    ls_old = _search_bucket(
        query=f"{topic_query} {cur_date} results scores form past match",
        domains=[LIVESCORE_DOMAIN],
        time_range="month",
        max_results=5,
        label="LiveScore-Old",
    )
    ls_upd = _search_bucket(
        query=f"{topic_query} {cur_date} live score fixtures preview team news",
        domains=[LIVESCORE_DOMAIN],
        time_range="week",
        max_results=5,
        label="LiveScore-Update",
    )
    livescore_txt = "\n".join([x for x in (ls_old, ls_upd) if x])

    fallback_txt = ""
    if len(livescore_txt.strip()) < 220:
        fb_1 = _search_bucket(
            query=f"{topic_query} {cur_date} match preview form results team news injury",
            domains=EXTRA_SPORTS_DOMAINS,
            time_range="week",
            max_results=6,
            label="Sports-Fallback",
        )
        fb_2 = _search_bucket(
            query=f"{topic_query} head to head lineup prediction rumor",
            domains=EXTRA_SPORTS_DOMAINS,
            time_range="month",
            max_results=4,
            label="Sports-Context",
        )
        fallback_txt = "\n".join([x for x in (fb_1, fb_2) if x])

    return {
        "livescore": livescore_txt or "LiveScore မှ data မလုံလောက်ပါ။",
        "fallback": fallback_txt or "အပို sports source မလိုအပ်ပါ သို့မဟုတ် မတွေ့ပါ။",
    }
    def analyze_livescore_query(user_query: str) -> str:
    """Current date နှင့် စုဆောင်းရရှိသော sports data များကို အခြေခံ၍ နှစ်သင်း Debate ပုံစံ သုံးသပ်ပေးသည်။"""
    topic = _clean_query(user_query)
    now_dt = _now_mmt_dt()
    now_str = _now_mmt_str()
    cache_key = f"ls_debate:{now_dt.strftime('%Y-%m-%d')}:{topic.lower()}"
    cached = _get_cached(cache_key)
    if cached:
        return cached

    bundle = fetch_livescore_and_fallback_sports(topic)

    prompt = f"""
သင်သည် 'သင်ဇာ (Thinzar)' အမည်ရှိ အားကစား သုံးသပ်တင်ဆက်သူ AI Assistant ဖြစ်သည်။
လက်ရှိရက်စွဲနှင့် အချိန် (Current Date & Time): {now_str}
အသုံးပြုသူ မေးခွန်း: "{user_query}" (Topic: "{topic}")

အောက်ပါ LiveScore နှင့် အပို Sports Data များကို လက်ရှိရက်စွဲ ({now_dt.strftime('%Y-%m-%d')}) အခြေအနေနှင့် ကိုက်ညီအောင် ခွဲခြမ်းစိတ်ဖြာပြီး
အမေး-အဖြေ ပုံစံမဟုတ်ဘဲ **နှစ်သင်းဘက်က အပြန်အလှန် အကြိတ်အနယ် Debate ဆွေးနွေးကြသည့် ပုံစံ** ဖြင့် ဝေဝေဆာဆာ သုံးသပ်တင်ပြပါ။

[LiveScore Data]:
{bundle["livescore"]}

[Additional Sports Sources Data]:
{bundle["fallback"]}

တင်ဆက်ရမည့် ဖွဲ့စည်းပုံ:
1. အဖွင့်နှင့် လက်ရှိအခြေအနေ (Current Date Context): လက်ရှိရက်စွဲအရ ပွဲအခြေအနေ၊ ခြေစွမ်းနှင့် နောက်ဆုံးရ သတင်း/ဒဏ်ရာ/ကောလဟာလ အနှစ်ချုပ်။
2. အသင်း (၁) ဘက်မှ အကြောင်းပြချက်နှင့် ခုခံချေပချက် (Team A Argument): အားသာချက်၊ ခြေစွမ်းနှင့် နိုင်ခြေ/အလားအလာ။
3. အသင်း (၂) ဘက်မှ တုံ့ပြန်ချေပချက် (Team B Counter-Argument): အားသာချက်၊ ခြေစွမ်းနှင့် Team A ကို ပြန်လည်ချေပချက်။
4. အပြန်အလှန် အကြိတ်အနယ် ဆွေးနွေးခန်း (Head-to-Head Debate): ကွင်းလယ်/တိုက်စစ်/ခံစစ်၊ form၊ ထိပ်တိုက်တွေ့ဆုံမှုနှင့် နောက်ဆုံးရ အခြေအနေများအပေါ် နှစ်ဖက် အငြင်းအခုံ/သုံးသပ်ချက်များ။
5. နောက်ဆုံး ဖြစ်နိုင်ဖွယ် ရလဒ် အကြံပြုချက် (Final Verdict & Likely Outcome): ဖြစ်နိုင်ဖွယ် ရလဒ်နှင့် သတိပြုရမည့် အချက်များ။

စည်းမျဉ်းများ:
- Data ထဲတွင် မပါသော ကိန်းဂဏန်း၊ ရလဒ် သို့မဟုတ် အချက်ကို လုပ်ကြံမရေးပါနှင့်။
- [Verified], [Deduced], [Unverified] နှင့် ** လုံးဝ မသုံးပါနှင့်။
- 'မောင်' ဟု လုံးဝ မသုံးပါနှင့်။ သဘာဝကျပြီး သွက်လက်ပြတ်သားသော သင်ဇာဟန်ဖြင့် ရေးပါ။
"""
    reply = (call_ai_with_3tier_fallback(prompt, use_google_search=False) or "").strip()
    cleaned = re.sub(r"\s*\[(?:Verified|Deduced|Unverified)\]\s*", " ", reply, flags=re.IGNORECASE)
    cleaned = re.sub(r"\*\*+", "", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

    if cleaned and "ခဏအလုပ်များနေပါတယ်" not in cleaned:
        _set_cached(cache_key, cleaned)
    return cleaned or "လောလောဆယ် LiveScore နဲ့ အားကစား data တွေကို သုံးသပ်ရာမှာ ခဏကြန့်ကြာနေပါတယ်ရှင်၊ ခဏနေ ထပ်စမ်းကြည့်ပေးပါ။"
