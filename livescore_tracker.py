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


def _search_livescore_bucket(query: str, time_range: str, max_results: int = 5) -> str:
    if not _ls_tavily:
        return ""
    try:
        res = _ls_tavily.search(
            query=query,
            topic="news",
            search_depth="basic",
            time_range=time_range,
            include_domains=[LIVESCORE_DOMAIN],
            max_results=max_results,
        )
        lines = []
        for idx, r in enumerate((res.get("results") or [])[:max_results], start=1):
            title = (r.get("title") or "").strip()
            content = re.sub(r"\s+", " ", (r.get("content") or "").strip())
            url = (r.get("url") or "").strip()
            if title or content:
                lines.append(f"{idx}. {title}: {content[:320]} ({url})")
        return "\n".join(lines)
    except Exception as e:
        print(f"LiveScore Tavily error ({time_range}): {e}")
        return ""


def fetch_livescore_old_and_updates(topic_query: str) -> dict[str, str]:
    """LiveScore domain မှ အရင်ပွဲရလဒ်/ခြေစွမ်း (old) နှင့် နောက်ဆုံးရ/လာမယ့် update (updates) ကို ခွဲထုတ်သည်။"""
    old_data = _search_livescore_bucket(
        query=f"{topic_query} results scores form past match",
        time_range="month",
        max_results=5,
    )
    update_data = _search_livescore_bucket(
        query=f"{topic_query} live score fixtures schedule preview update",
        time_range="week",
        max_results=5,
    )
    return {
        "old": old_data or "LiveScore မှ အရင်ပွဲ data မတွေ့သေးပါ။",
        "updates": update_data or "LiveScore မှ latest/upcoming update မတွေ့သေးပါ။",
    }
def analyze_livescore_query(user_query: str) -> str:
    """LiveScore old + update data ကို အခြေခံ၍ သင်ဇာဟန်ဖြင့် မြန်မာလို သုံးသပ်ချက် ထုတ်ပေးသည်။"""
    topic = _clean_query(user_query)
    cache_key = f"ls:{topic.lower()}"
    cached = _get_cached(cache_key)
    if cached:
        return cached

    bucket = fetch_livescore_old_and_updates(topic)
    now_str = _now_mmt_str()

    prompt = f"""
သင်သည် 'သင်ဇာ (Thinzar)' အမည်ရှိ မြန်မာမိန်းကလေးဟန် AI Assistant ဖြစ်သည်။
လက်ရှိအချိန်: {now_str}
အသုံးပြုသူ မေးခွန်း: "{user_query}" (Topic: "{topic}")

အောက်ပါ LiveScore အချက်အလက်များကိုသာ အခြေခံ၍ ရှင်းလင်းပြတ်သားစွာ ဖြေဆိုပြီး သုံးသပ်ပေးပါ။
ရလဒ်၊ ဂိုးအရေအတွက်၊ ရက်စွဲ သို့မဟုတ် အချက်အလက် မသေချာလျှင် ကိုယ်တိုင် မခန့်မှန်းလုပ်ကြံပါနှင့်။

[Old Data - အရင်ပွဲ ရလဒ် / ခြေစွမ်း]:
{bucket["old"]}

[Updates - နောက်ဆုံးရ / လာမယ့် ပွဲ Update များ]:
{bucket["updates"]}

ဖြေဆိုရမည့် ပုံစံ:
1. အရင်ပွဲ ရလဒ်နှင့် ခြေစွမ်း (Old):
2. နောက်ဆုံးရ / လာမယ့် ပွဲ Update:
3. ပွဲစဉ် သုံးသပ်ချက် (Analysis):

စည်းမျဉ်းများ:
- [Verified], [Deduced], [Unverified] နှင့် ** လုံးဝ မသုံးပါနှင့်။
- 'မောင်' ဟု လုံးဝ မသုံးပါနှင့်။ သဘာဝကျသော သင်ဇာဟန်ဖြင့် ရေးပါ။
"""
    reply = (call_ai_with_3tier_fallback(prompt, use_google_search=False) or "").strip()
    cleaned = re.sub(r"\s*\[(?:Verified|Deduced|Unverified)\]\s*", " ", reply, flags=re.IGNORECASE)
    cleaned = re.sub(r"\*\*+", "", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

    if cleaned and "ခဏအလုပ်များနေပါတယ်" not in cleaned:
        _set_cached(cache_key, cleaned)
    return cleaned or "လောလောဆယ် LiveScore အချက်အလက်ကို သုံးသပ်ရာမှာ ခဏကြန့်ကြာနေပါတယ်ရှင်၊ ခဏနေ ထပ်စမ်းကြည့်ပေးပါ။"

