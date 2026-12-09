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

TEAM_NEWS_DOMAINS = [
    "bbc.com",
    "theguardian.com",
    "skysports.com",
]

RUMOR_BUZZ_DOMAINS = [
    "football.london",
    "90min.com",
    "teamtalk.com",
    "givemesport.com",
]

_ls_tavily = TavilyClient(api_key=TAVILY_API_KEY) if TAVILY_API_KEY else None
_LIVESCORE_CACHE: dict[str, tuple[float, str]] = {}


def _now_mmt_str() -> str:
    now_mm = datetime.now(MM_TZ)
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


def _search_domains_bucket(
    query: str,
    domains: list[str],
    time_range: str = "week",
    max_results: int = 4,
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
                lines.append(f"{idx}. [{label}] {title}: {content[:300]} ({url})")
        return "\n".join(lines)
    except Exception as e:
        print(f"Sports Tavily error ({label}/{time_range}): {e}")
        return ""


def fetch_sports_intelligence_bundle(topic_query: str) -> dict[str, str]:
    """
    LiveScore (scores/results/fixtures), Team News/Injury (BBC/Guardian/Sky),
    နှင့် Rumor/Buzz (Football.london/90min/TEAMtalk/GiveMeSport) ကို ခွဲထုတ်သည်။
    """
    ls_old = _search_domains_bucket(
        query=f"{topic_query} results scores form past match",
        domains=[LIVESCORE_DOMAIN],
        time_range="month",
        max_results=4,
        label="LiveScore-Old",
    )
    ls_upd = _search_domains_bucket(
        query=f"{topic_query} live score fixtures schedule preview update",
        domains=[LIVESCORE_DOMAIN],
        time_range="week",
        max_results=4,
        label="LiveScore-Update",
    )
    team_news = _search_domains_bucket(
        query=f"{topic_query} team news injury suspension lineup preview",
        domains=TEAM_NEWS_DOMAINS,
        time_range="week",
        max_results=5,
        label="TeamNews",
    )
    rumor_news = _search_domains_bucket(
        query=f"{topic_query} rumor transfer news update buzz",
        domains=RUMOR_BUZZ_DOMAINS,
        time_range="week",
        max_results=4,
        label="Rumor",
    )

    livescore_combined = "\n".join([x for x in (ls_old, ls_upd) if x])
    return {
        "livescore": livescore_combined or "LiveScore မှ data မတွေ့သေးပါ။",
        "team_news": team_news or "Team news / injury data မတွေ့သေးပါ။",
        "rumors": rumor_news or "Rumor / buzz data မတွေ့သေးပါ။",
    }
def analyze_livescore_query(user_query: str) -> str:
    """
    LiveScore + Team News/Injury + Rumor data ကို ပေါင်းစပ်၍
    အားကစားရုပ်သံ အစီအစဉ်တင်ဆက်သူဟန် (အမေး-အဖြေ ၃ ပိုင်း) ဖြင့် သုံးသပ်ပေးသည်။
    """
    topic = _clean_query(user_query)
    cache_key = f"ls_v2:{topic.lower()}"
    cached = _get_cached(cache_key)
    if cached:
        return cached

    bundle = fetch_sports_intelligence_bundle(topic)
    now_str = _now_mmt_str()

    prompt = f"""
သင်သည် 'သင်ဇာ (Thinzar)' အမည်ရှိ အားကစားရုပ်သံ အစီအစဉ်တင်ဆက်သူ/သုံးသပ်သူဟန် AI Assistant ဖြစ်သည်။
လက်ရှိအချိန်: {now_str}
အသုံးပြုသူ မေးခွန်း: "{user_query}" (Topic: "{topic}")

အောက်ပါ ရရှိထားသော Source Data များကို အခြေခံ၍ Social Media တွင် ပရော်ဖက်ရှင်နယ် ဆန်ဆန် တင်နိုင်သော
အားကစားအစီအစဉ် အမေး-အဖြေ (၃ ပိုင်း) ပုံစံဖြင့် ကျကျနန သုံးသပ်တင်ပြပါ။

စည်းမျဉ်းများ:
1. Source data ထဲတွင် ပါရှိသော အချက်အလက်များကိုသာ အခြေခံပါ။ မသေချာသော ရလဒ်၊ ကိန်းဂဏန်း သို့မဟုတ် အချက်ကို လုပ်ကြံမရေးပါနှင့်။
2. TeamNews နှင့် Rumor/ကောလဟာလ တို့ကို ရောမထွေးဘဲ၊ ကောလဟာလ/သတင်းထွက်ချက်များကို "သတင်းထွက်ချက်အရ" ဟု သဘာဝကျကျ ခွဲခြားဖော်ပြပါ။
3. ခန့်မှန်းသုံးသပ်ချက်ကို အတိအကျ မှန်မည်ဟု အာမခံသည့်ပုံစံမဟုတ်ဘဲ analysis/အလားအလာ အနေဖြင့်သာ သုံးသပ်ပါ။
4. [Verified], [Deduced], [Unverified] နှင့် ** လုံးဝ မသုံးပါနှင့်။
5. 'မောင်' ဟု လုံးဝ မသုံးပါနှင့်။ ယဉ်ကျေးဖော်ရွေပြီး သွက်လက်ပြတ်သားသော သင်ဇာဟန်ဖြင့် ရေးပါ။

[LiveScore Data (Results, Form, Fixtures & Updates)]:
{bundle["livescore"]}

[Team News & Injury / Squad Updates]:
{bundle["team_news"]}

[Rumor & Media Buzz]:
{bundle["rumors"]}

အောက်ပါ ပုံစံအတိုင်း ရေးသားပါ —
အဖွင့်နှုတ်ဆက်စကား (တိုတိုရှင်းရှင်း)

အမေး ၁ - [ခြေစွမ်းနှင့် ပွဲအခြေအနေဆိုင်ရာ မေးခွန်း]
အဖြေ ၁ - [အရင်ပွဲရလဒ်၊ ခြေစွမ်းနှင့် လက်ရှိပွဲအခြေအနေ သုံးသပ်ချက်]

အမေး ၂ - [ဒဏ်ရာ/ပွဲပယ်၊ လူစာရင်းနှင့် ကောလဟာလ သတင်းများဆိုင်ရာ မေးခွန်း]
အဖြေ ၂ - [Team news/injury အခြေအနေ နှင့် ကောလဟာလ/သတင်းထွက်ချက်များ ခွဲခြားသုံးသပ်ချက်]

အမေး ၃ - [ကစားဟန်၊ အဓိက ကြည့်ရမည့်အချက်နှင့် ခန့်မှန်းသုံးသပ်ချက်ဆိုင်ရာ မေးခွန်း]
အဖြေ ၃ - [ကစားဟန်နှိုင်းယှဉ်ချက်၊ ဖြစ်နိုင်ခြေ/အလားအလာ နှင့် ခန့်မှန်းသုံးသပ်ချက်]

အပိတ်နှုတ်ဆက်စကား (တိုတိုရှင်းရှင်း)
"""
    reply = (call_ai_with_3tier_fallback(prompt, use_google_search=False) or "").strip()
    cleaned = re.sub(r"\s*\[(?:Verified|Deduced|Unverified)\]\s*", " ", reply, flags=re.IGNORECASE)
    cleaned = re.sub(r"\*\*+", "", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

    if cleaned and "ခဏအလုပ်များနေပါတယ်" not in cleaned:
        _set_cached(cache_key, cleaned)
    return cleaned or "လောလောဆယ် အားကစား data တွေကို စုစည်းသုံးသပ်ရာမှာ ခဏကြန့်ကြာနေပါတယ်ရှင်၊ ခဏနေ ထပ်စမ်းကြည့်ပေးပါ။"

