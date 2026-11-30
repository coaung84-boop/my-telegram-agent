import re
import time
import html
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
import requests
from bs4 import BeautifulSoup
from tavily import TavilyClient

from config import (
    MM_TZ,
    MYANMAR_WEEKDAYS,
    NEWS_CACHE_TTL_SECONDS,
    MAX_GROUP_MEDIA_AI_PER_HOUR,
    TELEGRAM_NEWS_CHANNELS,
    LOCAL_RSS_FEEDS,
    INTL_RSS_FEEDS,
    LOCAL_TRUSTED_DOMAINS,
    INTL_TRUSTED_DOMAINS,
    TAVILY_API_KEY,
)
from database import supabase
from ai_engine import call_ai_with_3tier_fallback
from memory_manager import _format_mm_timestamp, extract_search_terms

tavily_client = TavilyClient(api_key=TAVILY_API_KEY) if TAVILY_API_KEY else None

# --- Simple In-Memory Cache & Rate-Limit State for Group Media & News ---
_NEWS_CACHE: dict[str, tuple[float, str]] = {}
_GROUP_MEDIA_AI_TIMESTAMPS: list[float] = []
_REPORT_PROFILE_CACHE: tuple[float, list[dict]] = (0.0, [])

def _now_mmt() -> datetime:
    """မြန်မာစံတော်ချိန် (MMT / +06:30) လက်ရှိအချိန်ကို အမြဲပြန်ပေးသည်။"""
    return datetime.now(MM_TZ)


def _allow_group_media_ai() -> bool:
    now_ts = time.time()
    global _GROUP_MEDIA_AI_TIMESTAMPS
    _GROUP_MEDIA_AI_TIMESTAMPS = [t for t in _GROUP_MEDIA_AI_TIMESTAMPS if now_ts - t < 3600]
    if len(_GROUP_MEDIA_AI_TIMESTAMPS) >= MAX_GROUP_MEDIA_AI_PER_HOUR:
        return False
    _GROUP_MEDIA_AI_TIMESTAMPS.append(now_ts)
    return True


def _get_cached_news(cache_key: str) -> str | None:
    entry = _NEWS_CACHE.get(cache_key)
    if not entry:
        return None
    ts, val = entry
    if time.time() - ts <= NEWS_CACHE_TTL_SECONDS:
        return val
    _NEWS_CACHE.pop(cache_key, None)
    return None


def _set_cached_news(cache_key: str, val: str):
    _NEWS_CACHE[cache_key] = (time.time(), val)


def _strip_verification_tags(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(
        r"\s*\[(?:Verified|Deduced|Unverified)\]\s*",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"[ \t]+([။၊,.!?])", r"\1", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def smart_polish_reply(user_query: str, reply_text: str) -> str:
    base_text = _strip_verification_tags(reply_text)
    if not base_text:
        return ""

    has_numeric_or_outcome = bool(
        re.search(r"[0-9၀-၉]+\s*[-–:]\s*[0-9၀-၉]+", base_text)
        or any(k in base_text for k in ("အနိုင်", "ရှုံး", "သရေ", "ပိုများ", "ပိုနည်း", "တိုး", "လျော့", "win", "won", "lost", "draw"))
    )
    if not has_numeric_or_outcome:
        return base_text

    check_prompt = f"""
အောက်ပါ User မေးခွန်းနှင့် Assistant အဖြေကို ယုတ္တိရှိမှု (logical consistency) နှင့် ဂဏန်း/ရလဒ် မှန်ကန်မှုအရ စစ်ဆေးပါ။

စစ်ဆေးရမည့် အချက်များ:
1. ဂိုးရလဒ် / ကိန်းဂဏန်း (ဥပမာ A 3 - 2 B) နှင့် အနိုင်/အရှုံး/သရေ သုံးနှုန်းချက် ကိုက်ညီမှု ရှိမရှိ (ဥပမာ A က 2 ဂိုး၊ B က 3 ဂိုးဆိုရင် B နိုင်ပြီး A ရှုံးသည်)။
2. ရက်စွဲ၊ အချိန်၊ နှိုင်းယှဉ်ချက် နှင့် အကျိုးဆက် ယုတ္တိ ရှေ့နောက် ညီမညီ။
3. [Verified], [Deduced], [Unverified] စသည့် tag များ လုံးဝ မပါစေဘဲ သဘာဝကျသော မြန်မာစကားပြေဖြင့် ပြန်ရေးပါ။
4. မူရင်းအဖြေက ယုတ္တိရှိပြီး မှန်ကန်နေလျှင် tag ရှင်းထားသော အဖြေကိုသာ ပြန်ပေးပါ။ အပိုစကားလုံးများ မထည့်ပါနှင့်။

User Query:
{user_query}

Draft Reply:
{base_text}
"""
    try:
        checked = (call_ai_with_3tier_fallback(check_prompt, use_google_search=False) or "").strip()
        if checked and "ခဏအလုပ်များနေပါတယ်" not in checked:
            return _strip_verification_tags(checked)
    except Exception:
        pass

    return base_text


def cleanup_old_daily_reports(days_keep: int = 90):
    """daily_reports မှ သတ်မှတ်ရက် (default 90 days / 3 months) ကျော်သော မှတ်တမ်းဟောင်းများကို ဖျက်သည်။"""
    try:
        cutoff_dt = _now_mmt() - timedelta(days=days_keep)
        supabase.table("daily_reports").delete().lt("created_at", cutoff_dt.isoformat()).execute()
    except Exception as e:
        print(f"Error cleaning up old daily_reports: {e}")


def cleanup_old_group_messages():
    """raw_logs မှ ရက် ၃၀ ကျော်သော record များကို ဖျက်၍ storage ထိန်းညှိသည်။"""
    try:
        cutoff_dt = _now_mmt() - timedelta(days=30)
        supabase.table("raw_logs").delete().lt("created_at", cutoff_dt.isoformat()).execute()
    except Exception as e:
        print(f"Error cleaning up old raw_logs: {e}")
    cleanup_old_daily_reports(90)


def save_group_message(chat_id: int, chat_title: str, sender_name: str, message_text: str):
    """Group မှ message များကို raw_logs table ထဲ သိမ်းဆည်းသည်။"""
    try:
        clean_title = (chat_title or f"Group {chat_id}").strip()
        clean_sender = (sender_name or "Member").strip()
        clean_text = (message_text or "").strip()
        if not clean_text:
            return
        supabase.table("raw_logs").insert({
            "group_name": clean_title,
            "sender_name": clean_sender,
            "content_summary": clean_text,
            "is_read": False,
        }).execute()
    except Exception as e:
        print(f"Error saving raw_logs: {e}")


def get_available_group_names(limit: int = 1500) -> list:
    """raw_logs ထဲမှ ရက် ၃၀ အတွင်း group_name များကို စုစည်းပေးသည်။"""
    try:
        cutoff_iso = (_now_mmt() - timedelta(days=30)).isoformat()
        res = (
            supabase.table("raw_logs")
            .select("group_name")
            .gte("created_at", cutoff_iso)
            .limit(limit)
            .execute()
        )
        return sorted(list({
            (r.get("group_name") or "").strip()
            for r in (res.data or [])
            if (r.get("group_name") or "").strip()
        }))
    except Exception as e:
        print(f"Error fetching group names from raw_logs: {e}")
        return []


def resolve_group_name_from_text(query_text: str, available_groups: list) -> str | None:
    """User မေးခွန်းထဲက group နာမည်ကို available_groups ထဲက အနီးစပ်ဆုံး group နာမည်နှင့် ညှိပေးသည်။"""
    if not available_groups:
        return None
    q_clean = re.sub(r"[^\w\u1000-\u109F]+", " ", (query_text or "").lower()).strip()
    q_compact = re.sub(r"\s+", "", q_clean)

    for g in available_groups:
        g_low = g.lower()
        g_compact = re.sub(r"[^\w\u1000-\u109F]+", "", g_low)
        if g_low in q_clean or (g_compact and g_compact in q_compact):
            return g

    stop_tokens = {
        "report", "reports", "summary", "summaries", "group", "groups", "all",
        "today", "yesterday", "week", "last", "this", "month", "daily", "weekly", "monthly",
        "umg", "agm", "management", "analysis", "brief", "operation", "operations", "ops",
        "အနှစ်ချုပ်", "ခြုံငုံ", "သုံးသပ်", "သုံးသပ်ချက်", "တင်ပြ", "ဒီနေ့", "ယနေ့", "မနေ့", "ဒီအပတ်", "ဒီလ",
    }
    best_group = None
    best_score = 0
    q_tokens = [t for t in q_clean.split() if len(t) >= 2 and t not in stop_tokens]
    for g in available_groups:
        g_tokens = [
            t for t in re.sub(r"[^\w\u1000-\u109F]+", " ", g.lower()).split()
            if len(t) >= 2 and t not in stop_tokens
        ]
        score = sum(1 for qt in q_tokens if any(qt in gt or gt in qt for gt in g_tokens))
        if score > best_score:
            best_score = score
            best_group = g
    return best_group if best_score >= 1 else None


def _get_period_bounds_mmt(period_mode: str):
    now_mm = _now_mmt()
    today_start = datetime(now_mm.year, now_mm.month, now_mm.day, 0, 0, 0, tzinfo=MM_TZ)

    if period_mode == "yesterday":
        s_dt = today_start - timedelta(days=1)
        e_dt = today_start
        label = f"Yesterday ({s_dt.date()})"
    elif period_mode == "this_week":
        s_dt = today_start - timedelta(days=now_mm.weekday())
        e_dt = today_start + timedelta(days=1)
        label = f"This Week ({s_dt.date()} to {now_mm.date()})"
    elif period_mode == "last_week":
        this_week_start = today_start - timedelta(days=now_mm.weekday())
        s_dt = this_week_start - timedelta(days=7)
        e_dt = this_week_start
        label = f"Last Week ({s_dt.date()} to {(e_dt - timedelta(seconds=1)).date()})"
    elif period_mode == "this_month":
        s_dt = datetime(now_mm.year, now_mm.month, 1, 0, 0, 0, tzinfo=MM_TZ)
        e_dt = today_start + timedelta(days=1)
        label = f"This Month ({s_dt.date()} to {now_mm.date()})"
    else:
        s_dt = today_start
        e_dt = today_start + timedelta(days=1)
        label = f"Today ({now_mm.date()})"

    return s_dt.isoformat(), e_dt.isoformat(), label


def _get_date_bounds_mmt(day_mode: str):
    return _get_period_bounds_mmt("yesterday" if day_mode == "yesterday" else "today")


def _filter_logs_by_mmt_range(logs: list, start_iso: str, end_iso: str) -> list:
    """Timestamp များကို MMT (+06:30) သို့ ပြောင်းပြီး ရက်စွဲအတိအကျ စစ်ထုတ်သည်။"""
    s_dt = datetime.fromisoformat(start_iso)
    e_dt = datetime.fromisoformat(end_iso)
    out = []
    for l in logs:
        raw_ts = l.get("created_at")
        if not raw_ts:
            continue
        try:
            dt_obj = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
            dt_mm = dt_obj.replace(tzinfo=MM_TZ) if dt_obj.tzinfo is None else dt_obj.astimezone(MM_TZ)
            if s_dt <= dt_mm < e_dt:
                out.append(l)
        except Exception:
            pass
    return out


def _get_group_report_profile(group_name: str | None = None) -> dict:
    """group_report_profiles table မှ background situation profile ကို ဆွဲယူသည်။"""
    global _REPORT_PROFILE_CACHE
    now_ts = time.time()
    cached_ts, cached_rows = _REPORT_PROFILE_CACHE
    rows = cached_rows

    if not cached_rows or (now_ts - cached_ts) > 60:
        try:
            res = (
                supabase.table("group_report_profiles")
                .select("*")
                .eq("is_active", True)
                .execute()
            )
            rows = res.data or []
            _REPORT_PROFILE_CACHE = (now_ts, rows)
        except Exception as e:
            print(f"Error loading report profile from group_report_profiles: {e}")
            rows = cached_rows or []

    if not rows:
        return {}

    by_scope = {
        (r.get("scope_key") or "").strip().lower(): r
        for r in rows
        if (r.get("scope_key") or "").strip()
    }
    if group_name:
        g_key = group_name.strip().lower()
        if g_key in by_scope:
            return by_scope[g_key]
    return by_scope.get("default") or {}


def _collect_per_group_reports_bundle(
    logs: list,
    start_iso: str | None = None,
    end_iso: str | None = None,
    period_label: str = "",
) -> str:
    """Group တစ်ခုချင်းစီ၏ report များကို စုစည်းပေးသည် (daily_reports မှ ဦးစားပေးရှာပြီး မရှိလျှင် group logs မှ ထုတ်ယူသည်။)"""
    group_names = sorted({
        (l.get("group_name") or "").strip()
        for l in (logs or [])
        if (l.get("group_name") or "").strip()
    })
    if not group_names:
        return ""

    saved_by_group: dict[str, str] = {}
    try:
        q = supabase.table("daily_reports").select("report_content, created_at").order("id", desc=True).limit(250)
        if start_iso:
            q = q.gte("created_at", start_iso)
        if end_iso:
            q = q.lt("created_at", end_iso)
        rows = q.execute().data or []
        for r in reversed(rows):
            rc = (r.get("report_content") or "").strip()
            if not rc or "Group: All Groups" in rc:
                continue
            for g in group_names:
                if f"Group: {g} |" in rc and g not in saved_by_group:
                    saved_by_group[g] = rc
    except Exception as e:
        print(f"Error reading saved group reports from daily_reports: {e}")

    sections: list[str] = []
    used_chars = 0
    max_bundle_chars = 24000

    for g in group_names:
        g_rep = saved_by_group.get(g)
        if not g_rep:
            g_logs = [l for l in (logs or []) if (l.get("group_name") or "").strip() == g]
            if not g_logs:
                continue
            g_raw = _sample_logs_fairly_by_group(g_logs, max_total_chars=6000, per_group_cap=40)
            if not g_raw:
                continue
            g_prompt = f"""
အောက်ပါ "{g}" group ၏ မှတ်တမ်းများ ({period_label or 'Latest'}) ကို အခြေခံ၍ အချက်အလက် စုံလင်စွာ Group Report ရေးပါ။
- Branch/ရုံး/ရုံးခွဲ၊ Agent/အေးဂျင့် (network/operational highlights အပါအဝင်)၊ TP/Third party/TPT (summary အချက်များ အပါအဝင်) နှင့် ထူးခြားဆောင်ရွက်ချက်များ ထည့်ပါ။
- AGM Ma April၊ Regional Manager နှင့် Supervisor များ၏ ဆွေးနွေး/ဆုံးဖြတ်ချက်များ၊ National level ဆုံးဖြတ်ရန်လိုအပ်ချက်နှင့် UMG reporting အချက်များကို ဖော်ပြပါ။
- သီးသန့် မတောင်းဆိုဘဲ routine count စာရင်းအသေးစိတ်များကို မချဲ့ကားပါနှင့်။
- [Verified], [Deduced], [Unverified] နှင့် ** မသုံးပါနှင့်။ "• " bullet points ဖြင့် ရေးပါ။

မှတ်တမ်းများ:
{g_raw}
"""
            generated = (call_ai_with_3tier_fallback(g_prompt, use_google_search=False) or "").strip()
            if generated and "ခဏအလုပ်များနေပါတယ်" not in generated:
                g_rep = f"Group: {g} | Period: {period_label or 'Latest'}\n{_strip_verification_tags(generated)}"

        if g_rep:
            block = f"=== {g} ===\n{g_rep}"
            if used_chars + len(block) + 2 > max_bundle_chars:
                break
            sections.append(block)
            used_chars += len(block) + 2

    return "\n\n".join(sections)


def build_management_analysis_report(
    per_group_reports_text: str,
    user_query: str = "",
    period_label: str = "",
) -> str:
    """Group တစ်ခုချင်းစီ၏ report များကို အခြေခံ၍ National Operation Manager ရှုထောင့်မှ ခြုံငုံသုံးသပ်ချက် ထုတ်ပေးသည်။"""
    cleaned_bundle = (per_group_reports_text or "").strip()
    if not cleaned_bundle:
        return ""

    prof = _get_group_report_profile(None)
    ctx_note = (prof.get("situation_summary") or "").strip()
    prompt = (
        f"သင်သည် Beexprss ၏ National Operation Manager ကိုယ်တိုင် AGM Ma April နှင့် UMG Management ထံ တင်ပြသည့် ({period_label or 'Latest'}) ခြုံငုံသုံးသပ်ချက်ကို ရေးသားရမည် ('National Operation Manager ထံ တင်ပြမည့်' ဟု မရေးပါနှင့်)။\n"
        f"Background Context: {ctx_note or 'Beexprss National Operations across Branches, Agents, Fleet, and Third Party (TP/TPT) partners.'}\n"
        f"User Request: {user_query or 'Management analysis report from per-group reports'}\n\n"
        "အောက်ပါ Group report များအားလုံးကို ပေါင်းစပ်၍ National Operation Manager ရှုထောင့်မှ ခြုံငုံသုံးသပ်ပါ:\n"
        "- National Operations Synthesis & Cross-Channel Trends (Branch/ရုံး/ရုံးခွဲ၊ Agent/အေးဂျင့် network & operations၊ TP/Third party/TPT/MDYTP နှင့် Fleet တို့၏ ခြုံငုံအခြေအနေနှင့် အရင်းခံ အကြောင်းရင်းများ)\n"
        "- National Escalations & Decisions Needed (အရေးကြီး escalation များနှင့် ဆုံးဖြတ်/ကြပ်မတ်ရန် လိုအပ်ချက်များ)\n"
        "- AGM Ma April & UMG Management Highlights & Action Priorities (trend သုံးသပ်ချက်များ၊ ထပ်တလဲလဲ ဖြစ်ပွားနေသော ပြဿနာများ [recurring issues] နှင့် ဦးစားပေး action plan များ)\n\n"
        "စည်းမျဉ်းများ:\n"
        "1. ယဉ်ကျေးဖော်ရွေစွာ စတင်/အဆုံးသတ်ပါ။\n"
        "2. Group report များတွင် မပါသော အချက်ကို လုပ်ကြံမရေးပါနှင့်။ မတောင်းဆိုဘဲ routine count စာရင်းအသေးစိတ်ကို မချဲ့ကားပါနှင့်။\n"
        "3. [Verified], [Deduced], [Unverified] နှင့် ** လုံးဝ မသုံးပါနှင့်။ '• ' နှင့် '- ' bullet points များဖြင့် ရေးပါ။\n\n"
        f"Per-Group Reports Bundle:\n{cleaned_bundle[:24000]}"
    )
    analysis_out = call_ai_with_3tier_fallback(prompt, use_google_search=False)
    if not analysis_out or "ခဏအလုပ်များနေပါတယ်" in analysis_out:
        return ""
    return _strip_verification_tags(analysis_out)


def _detect_report_focus(user_query: str) -> str:
    q = (user_query or "").lower()
    if any(k in q for k in ["management", "umg", "agm", "analysis", "သုံးသပ်", "တင်ပြ"]):
        return "management_brief"
    if any(k in q for k in ["ပြဿနာ", "အမှား", "issue", "problem", "error", "false", "complain", "တိုင်ကြား", "နှောင့်နှေး", "delay"]):
        return "issues_and_alerts"
    if any(k in q for k in ["လုပ်ရမယ်", "တာဝန်", "action", "task", "todo", "follow up", "ပို့ရန်", "စစ်ရန်"]):
        return "action_items"
    if any(k in q for k in ["ဆုံးဖြတ်", "အတည်ပြု", "decision", "approve", "policy", "rule", "ပြောင်း"]):
        return "decisions"
    if any(k in q for k in ["ဂဏန်း", "စာရင်း", "amount", "count", "qty", "revenue", "ငွေ", "percent", "%", "number"]):
        return "metrics_and_numbers"
    return "focused_summary"


def _sample_logs_fairly_by_group(logs: list, max_total_chars: int = 14000, per_group_cap: int = 45) -> str:
    if not logs:
        return ""
    by_group: dict[str, list[dict]] = {}
    for item in logs:
        g_name = (item.get("group_name") or "Group").strip()
        by_group.setdefault(g_name, []).append(item)

    selected: list[dict] = []
    for _, g_rows in by_group.items():
        selected.extend(g_rows[-per_group_cap:])
    selected.sort(key=lambda x: str(x.get("created_at") or ""))

    lines: list[str] = []
    used_chars = 0
    for r in selected:
        line = (
            f"[{r.get('group_name', '')} | {r.get('sender_name', 'Member')} | "
            f"{_format_mm_timestamp(r.get('created_at'))}]: {r.get('content_summary', '')}"
        )
        if used_chars + len(line) + 1 > max_total_chars:
            break
        lines.append(line)
        used_chars += len(line) + 1
    return "\n".join(lines)


def _mark_logs_read_batch(log_ids: list):
    clean_ids = [lid for lid in log_ids if lid is not None]
    if not clean_ids:
        return
    try:
        supabase.table("raw_logs").update({"is_read": True}).in_("id", clean_ids).execute()
    except Exception:
        for lid in clean_ids:
            try:
                supabase.table("raw_logs").update({"is_read": True}).eq("id", lid).execute()
            except Exception:
                pass


def fetch_group_messages(
    group_name: str | None = None,
    query_text: str = "",
    limit: int = 120,
    period: str = "recent",
) -> list:
    """raw_logs မှတ်တမ်းများကို group_name / period (MMT) / query_text ဖြင့် ရှာဖွေသည်။"""
    try:
        cutoff_iso = (_now_mmt() - timedelta(days=30)).isoformat()
        rows = list(reversed(
            supabase.table("raw_logs")
            .select("*")
            .gte("created_at", cutoff_iso)
            .order("id", desc=True)
            .limit(500)
            .execute()
            .data or []
        ))
        if period in ("today", "yesterday"):
            start_iso, end_iso, _ = _get_date_bounds_mmt(period)
            rows = _filter_logs_by_mmt_range(rows, start_iso, end_iso)
    except Exception as e:
        print(f"Error reading raw_logs: {e}")
        return []

    normalized = []
    for r in rows:
        title = (r.get("group_name") or "").strip() or "Group"
        txt = r.get("content_summary") or r.get("message_text") or ""
        normalized.append({
            "chat_title": title,
            "sender_name": r.get("sender_name") or "Member",
            "message_text": txt,
            "created_at": r.get("created_at") or "",
        })

    if group_name:
        g_low = group_name.lower()
        g_comp = re.sub(r"[^\w\u1000-\u109F]+", "", g_low)
        filtered = [
            item for item in normalized
            if g_low in item["chat_title"].lower()
            or (g_comp and g_comp in re.sub(r"[^\w\u1000-\u109F]+", "", item["chat_title"].lower()))
        ]
        if filtered:
            normalized = filtered

    terms = extract_search_terms(query_text)
    raw_tokens = [
        tok for tok in re.findall(r"[\w\u1000-\u109F]+", (query_text or "").lower())
        if len(tok) >= 2 and tok not in {"ဘာလဲ", "ဘာပြော", "ပြောသွား", "ပြောထား", "group", "report", "summary"}
    ]
    search_terms = list(dict.fromkeys(list(terms or []) + raw_tokens))

    if search_terms and period not in ("today", "yesterday"):
        scored = []
        for item in normalized:
            hay = f"{item['chat_title']} {item['sender_name']} {item['message_text']}".lower()
            hits = sum(1 for t in search_terms if t.lower() in hay)
            if hits > 0:
                scored.append((hits, item))
        if scored:
            scored.sort(key=lambda x: x[0], reverse=True)
            top_matched = [x[1] for x in scored[:limit]]
            seen_keys = set((x["chat_title"], x["sender_name"], x["message_text"], x["created_at"]) for x in top_matched)
            for item in normalized[:25]:
                k = (item["chat_title"], item["sender_name"], item["message_text"], item["created_at"])
                if k not in seen_keys and len(top_matched) < limit:
                    seen_keys.add(k)
                    top_matched.append(item)
            return top_matched

    return normalized[:limit]


def get_group_report(user_query: str = "", exact_group_name: str = None, day_mode: str = None) -> str:
    """raw_logs မှ လိုအပ်သည့် အချက်အလက်ကို focus နှင့် period အလိုက် intelligent summary ထုတ်ပေးသည်။"""
    cleanup_old_group_messages()
    q_low = (user_query or "").lower()

    resolved_period = day_mode
    if not resolved_period:
        if "မနေ့" in q_low or "yesterday" in q_low:
            resolved_period = "yesterday"
        elif "ပြီးခဲ့တဲ့အပတ်" in q_low or "last week" in q_low:
            resolved_period = "last_week"
        elif "ဒီအပတ်" in q_low or "this week" in q_low:
            resolved_period = "this_week"
        elif "ဒီလ" in q_low or "this month" in q_low:
            resolved_period = "this_month"
        elif "ဒီနေ့" in q_low or "today" in q_low or "ယနေ့" in q_low:
            resolved_period = "today"

    start_iso, end_iso, date_label = (None, None, None)
    if resolved_period in {"today", "yesterday", "this_week", "last_week", "this_month"}:
        start_iso, end_iso, date_label = _get_period_bounds_mmt(resolved_period)

    cutoff_iso = (_now_mmt() - timedelta(days=30)).isoformat()
    query = supabase.table("raw_logs").select("*").gte("created_at", cutoff_iso).order("id", desc=True)
    if not start_iso and not end_iso and not exact_group_name:
        query = query.eq("is_read", False)

    fetch_cap = 2000 if resolved_period in {"this_week", "last_week", "this_month"} else 800
    logs = list(reversed(query.limit(fetch_cap).execute().data or []))
    if start_iso and end_iso:
        logs = _filter_logs_by_mmt_range(logs, start_iso, end_iso)

    focus_mode = _detect_report_focus(user_query)
    q_low_check = (user_query or "").lower()
    explicit_group_asked = any(w in q_low_check for w in ["group", "ဂရု", "ရုံး", "branch", "team", "region", "pic", "fleet", "agent", "tp", "tpt"])
    effective_exact_group = None if (focus_mode == "management_brief" and not explicit_group_asked) else exact_group_name

    matched_group = effective_exact_group
    if effective_exact_group:
        logs = [l for l in logs if l.get("group_name") == effective_exact_group]
    elif logs and focus_mode != "management_brief":
        all_groups = list({l.get("group_name") for l in logs if l.get("group_name")})
        matched_group = resolve_group_name_from_text(user_query, all_groups)
        if matched_group:
            logs = [l for l in logs if l.get("group_name") == matched_group]

    if not logs:
        scope = f" [{matched_group}]" if matched_group else ""
        return f"{date_label or 'လတ်တလော'}{scope} အတွက် မှတ်တမ်း မရှိသေးပါဘူးရှင်"

    priority_terms = ("agent", "network", "အေးဂျင့်", "third party", "tpt", "tp", "fleet", "region", "branch", "ရုံး", "agm")
    prioritized_logs = [
        l for l in logs
        if any(k in f"{l.get('group_name') or ''} {l.get('content_summary') or ''}".lower() for k in priority_terms)
    ]
    other_logs = [l for l in logs if l not in prioritized_logs]
    ordered_logs = prioritized_logs + other_logs
    char_budget = 34000 if resolved_period in {"this_week", "last_week", "this_month"} else 26000
    per_g_cap = 100 if resolved_period in {"this_week", "last_week", "this_month"} else 65
    raw_text = _sample_logs_fairly_by_group(ordered_logs, max_total_chars=char_budget, per_group_cap=per_g_cap)
    header_info = f"Group: {matched_group or 'All Groups'} | Period: {date_label or 'Unread'} | Focus: {focus_mode}"

    focus_instruction_map = {
        "issues_and_alerts": "ပြဿနာများ၊ အမှားအယွင်းများ၊ နှောင့်နှေးမှုများနှင့် သတိပြုစရာ alert များကိုသာ ဦးစားပေး ထုတ်ပြပါ။ သက်ဆိုင်မဲ့ ရိုးရိုး update များကို ချန်ထားပါ။",
        "action_items": "လုပ်ဆောင်ရမယ့် အလုပ်များ၊ တာဝန်ပေးချက်များ၊ follow-up လုပ်ရမယ့် အချက်များကိုသာ ရှင်းရှင်းလင်းလင်း ထုတ်ပြပါ။",
        "decisions": "ဆုံးဖြတ်ချက်များ၊ အတည်ပြုချက်များ၊ rule/process ပြောင်းလဲမှုများကိုသာ ဦးစားပေး ထုတ်ပြပါ။",
        "metrics_and_numbers": "ကိန်းဂဏန်းများ၊ ပမာဏများ၊ ငွေကြေး/rate/target/count ဆိုင်ရာ အချက်အလက်များကိုသာ အဓိက ထုတ်ပြပါ။",
        "focused_summary": "မေးခွန်းနှင့် သက်ဆိုင်သော အချက်အလက်များကို ချန်မထားဘဲ ပြည့်ပြည့်စုံစုံ ခြုံငုံဖော်ပြပါ (စာရှည်လျှင်လည်း ပြည့်စုံမှုကို ဦးစားပေးပါ)။",
    }
    focus_rule = focus_instruction_map.get(focus_mode, focus_instruction_map["focused_summary"])
    if matched_group:
        role_scope_rule = (
            "သက်ဆိုင်ရာ group report အနေဖြင့် (Agent group ဖြစ်လျှင် network coverage/အခြေအနေနှင့် operational highlights များ၊ "
            "TP/Third party group ဖြစ်လျှင် summary/operational အချက်အလက်များ အပါအဝင်) Branch/ရုံး/ရုံးခွဲ၊ Agent/အေးဂျင့်၊ TP/Third party/TPT "
            "(ဥပမာ Pyay agent / ပြည်အေးဂျင့်၊ Third party SDG၊ TKTTP3) အခြေအနေနှင့် ထူးခြားဆောင်ရွက်ချက်များ၊ AGM Ma April၊ Regional Manager နှင့် "
            "Supervisor များ ဝင်ရောက်ဆွေးနွေးခဲ့မှုနှင့် ဆုံးဖြတ်ချက်များ၊ National level ဆုံးဖြတ်ရန်/ဖြေရှင်းရန် လိုအပ်ချက်နှင့် "
            "AGM Ma April / UMG reporting အချက်များကို အသေးစိတ် ပြည့်ပြည့်စုံစုံ ဖော်ပြပါ။"
        )
    else:
        role_scope_rule = (
            "All group summary report အတွက် channel ခွဲရာတွင် Branch channel အတွက် All region / All region PIC group များ၊ "
            "Yangon branches Operation report group၊ Fleet management group နှင့် အခြား group များမှ ရုံး/ရုံးခွဲ အချက်အလက်များ၊ "
            "Agent channel အတွက် Agent team group ၏ network/operational summary အချက်များနှင့် အခြား group များမှ Agent ဆိုင်ရာ အချက်အလက်များ၊ "
            "TP / Third party / TPT channel အတွက် Third party team group နှင့် အခြား group များမှ TP/Third party/TPT/MDYTP ဆိုင်ရာ summary "
            "အချက်အလက်များကို ပြည့်ပြည့်စုံစုံ ပေါင်းစပ်ယူပါ။ ထူးခြားဆောင်ရွက်ချက်များ၊ National level ဆုံးဖြတ်ရန်/ဖြေရှင်းရန် လိုအပ်ချက်နှင့် "
            "AGM Ma April / UMG reporting အချက်များကိုလည်း ခွဲခြားဖော်ပြပြီး Branch/Branches/ရုံး/ရုံးခွဲ တို့ကို ရုံး၊ ရုံးခွဲ သို့မဟုတ် မူရင်းအတိုင်း ရေးပါ။"
        )
    prof = _get_group_report_profile(matched_group)
    prof_lines = []
    if (prof.get("situation_summary") or "").strip():
        prof_lines.append(
            f"- လက်ရှိ Background Situation (Context အဖြစ်သာ ကိုးကားရန်၊ group chat ထဲ မပါသည့်အချက်ကို လုပ်ကြံမရေးရန်): {prof['situation_summary'].strip()}"
        )
    if (prof.get("focus_keywords") or "").strip():
        prof_lines.append(
            f"- ဦးစားပေး ရှာဖွေဖော်ပြရမည့် Keywords/Topics: {prof['focus_keywords'].strip()}"
        )
    if (prof.get("ignore_topics") or "").strip():
        prof_lines.append(
            f"- ချန်ထားရမည့် မလိုအပ်သော အကြောင်းအရာများ: {prof['ignore_topics'].strip()}"
        )
    if (prof.get("report_format") or "").strip():
        prof_lines.append(
            f"- Report ရေးသားပုံ Style: {prof['report_format'].strip()}"
        )
    profile_block = ("\nBackground Situation Profile:\n" + "\n".join(prof_lines) + "\n") if prof_lines else ""

    prompt = f"""
အောက်ပါတို့မှာ Telegram Group များမှ ရရှိထားသော မက်ဆေ့ခ်ျများနှင့် ပုံ/ဖိုင် အနှစ်ချုပ်များ ဖြစ်သည်။
({header_info})
အသုံးပြုသူ၏ မေးခွန်း/လိုအပ်ချက်: "{user_query or 'အဓိက အနှစ်ချုပ်'}"
{profile_block}
မြန်မာမိန်းကလေးတစ်ယောက်လို သဘာဝကျကျ ရင်းနှီးဖော်ရွေစွာ ပြောပါ။
- {role_scope_rule}
- {focus_rule}

- ကဏ္ဍခေါင်းစဉ်ကြီးများ (ဥပမာ ပုံမှန်မဟုတ်သော ပြဿနာများ၊ ဆုံးဖြတ်ချက် အသစ်များ၊ လုပ်ငန်းတာဝန်များ စသည်) လုံးဝ မထည့်ပါနှင့်။
- [Verified]၊ [Deduced]၊ [Unverified] စသည့် tag များ လုံးဝ မထည့်ပါနှင့်။
- ရိုးရိုးနှုတ်ဆက်စကားများနှင့် မလိုအပ်သော စကားပိုများကို ဖယ်ထုတ်ပြီး "• " bullet points များဖြင့် ရေးပါ။
- All groups summary ကို daily/weekly/monthly တောင်းတာဖြစ်လျှင် Telegram group နာမည်အလိုက် မခွဲဘဲ Branch / ရုံး / ရုံးခွဲ၊ Agent / အေးဂျင့်၊ TP / Third party / TPT စသည့် Channel အလိုက် ခွဲခြားပြီး "• " bullet points များဖြင့် ရေးပါ (မသက်ဆိုင်သော group/အချက်ကို အတင်းထည့်မရေးပါနှင့်)။- English စာသား/အချက်အလက်များကို မူရင်း English အတိုင်း ထားပါ။
- ** (bold asterisks) လုံးဝ မသုံးပါနှင့်။

ဒေတာများ:
{raw_text}
"""
    report_text = call_ai_with_3tier_fallback(prompt, use_google_search=False)
    try:
        supabase.table("daily_reports").insert({"report_content": f"[{header_info}]\n{report_text}"}).execute()
    except Exception:
        pass

    if not date_label and not exact_group_name:
        _mark_logs_read_batch([l.get("id") for l in logs])

    base_output = f"{header_info}\n\n{report_text}"
    want_mgmt_report = (
        focus_mode == "management_brief"
        or any(k in q_low for k in ["management", "umg", "agm", "analysis", "သုံးသပ်", "တင်ပြ"])
    )
    if want_mgmt_report and report_text and "ခဏအလုပ်များနေပါတယ်" not in report_text:
        per_group_bundle = _collect_per_group_reports_bundle(
            logs=logs,
            start_iso=start_iso,
            end_iso=end_iso,
            period_label=date_label or "Unread",
        )
        mgmt_report = build_management_analysis_report(
            per_group_reports_text=per_group_bundle or report_text,
            user_query=user_query,
            period_label=date_label or "Unread",
        )
        if mgmt_report:
            return f"{header_info}\n\n--- Management Submission Report ---\n\n{mgmt_report}"

    return base_output


def generate_all_groups_summary(period: str = "today") -> str:
    """Today / Yesterday အလိုက် Group မှတ်တမ်းများကို စုစည်း၍ bullet point summary ထုတ်ပေးသည်။"""
    return get_group_report(f"{period} summary", exact_group_name=None, day_mode=period)


def handle_group_query(user_message: str, route: dict) -> str:
    """Group ထဲက လူတစ်ယောက်ယောက် ပြောထားတာ သို့မဟုတ် အကြောင်းအရာကို အဓိက information နဲ့ လိုရင်း သုံးသပ်၍ ပြန်ပြောပေးသည်။"""
    available_groups = get_available_group_names()
    group_name = route.get("group_name") or resolve_group_name_from_text(user_message, available_groups)
    period = route.get("period") or "recent"
    mode = route.get("group_mode") or "query"

    if mode == "summary" or any(w in user_message.lower() for w in ["summary", "အနှစ်ချုပ်", "ခြုံငုံ", "report"]):
        day_m = period if period in ["today", "yesterday", "this_week", "last_week", "this_month"] else None
        return get_group_report(user_message, exact_group_name=group_name, day_mode=day_m)

    rows = fetch_group_messages(group_name=group_name, query_text=user_message, limit=150, period=period)
    if not rows:
        return f"\"{group_name or 'သက်ဆိုင်ရာ Group'}\" ထဲမှာ မှတ်တမ်း မရှိသေးပါဘူးရှင်"

    lines = [
        f"[{_format_mm_timestamp(r['created_at'])} | Group: {r['chat_title']} | {r['sender_name']}]: {r['message_text']}"
        for r in reversed(rows)
    ]
    logs_block = "\n".join(lines)
    now_mm = _now_mmt()
    now_str = now_mm.strftime(f"%Y-%m-%d ({MYANMAR_WEEKDAYS[now_mm.weekday()]}) %H:%M MMT (+06:30)")

    prompt = f"""
လက်ရှိအချိန်: {now_str}
အောက်ပါတို့မှာ Telegram Group ထဲမှ စကားပြောဆိုမှု မှတ်တမ်းများ ဖြစ်သည်။
အသုံးပြုသူ မေးထားသည့် လူ/အကြောင်းအရာနှင့် ပတ်သက်၍ အဓိက information နှင့် လိုရင်းကို သုံးသပ်ပြီး ပြန်ပြောပြပေးပါ။
1. မြန်မာမိန်းကလေးတစ်ယောက်လို သဘာဝကျကျ ရင်းနှီးဖော်ရွေစွာ ပြောပါ ('မောင်' ဟု မသုံးပါနှင့်)။
2. [Verified]၊ [Deduced]၊ [Unverified] စသည့် tag များ လုံးဝ မထည့်ပါနှင့်။
3. မေးထားသည့် အချက်/လူနှင့် မသက်ဆိုင်သော အခြားလူများ၏ စကားများကို မထည့်ပါနှင့်။
4. ** (bold asterisks) လုံးဝ မသုံးပါနှင့်။

လက်ရှိ မေးခွန်း: {user_message}
Group မှတ်တမ်းများ:
{logs_block[:14000]}
"""
    return call_ai_with_3tier_fallback(prompt, use_google_search=False)


# --- Trusted News Fetchers (Telegram Channels + RSS + Domain Web Search + Tavily) ---
def _clean_html_text(raw_html: str) -> str:
    if not raw_html:
        return ""
    txt = html.unescape(raw_html)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


def _fetch_telegram_channel_posts(username: str, source_label: str, limit: int = 5) -> list[str]:
    """Public Telegram channel web preview (t.me/s/<username>) မှ နောက်ဆုံးပို့စ်များ ဖတ်ယူသည်။"""
    url = f"https://t.me/s/{username}"
    headers = {"User-Agent": "Mozilla/5.0"}
    items = []
    try:
        resp = requests.get(url, headers=headers, timeout=8)
        if resp.status_code != 200:
            return items
        soup = BeautifulSoup(resp.text, "html.parser")
        msg_divs = soup.select(".tgme_widget_message_text")
        for div in reversed(msg_divs):
            txt = _clean_html_text(str(div))
            if len(txt) >= 25:
                items.append(f"[{source_label} - TG] {txt[:260]}")
            if len(items) >= limit:
                break
    except Exception as e:
        print(f"TG channel fetch error ({username}): {e}")
    return items


def _fetch_rss_headlines(feed_name: str, feed_url: str, limit: int = 5) -> list[str]:
    """RSS / Atom feed မှ သတင်းခေါင်းစဉ်နှင့် အကျဉ်းများ ဖတ်ယူသည်။"""
    headers = {"User-Agent": "Mozilla/5.0"}
    items = []
    try:
        resp = requests.get(feed_url, headers=headers, timeout=8)
        if resp.status_code != 200 or not resp.content:
            return items
        root = ET.fromstring(resp.content)
        entries = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
        for entry in entries[:limit]:
            title_el = entry.find("title")
            if title_el is None:
                title_el = entry.find("{http://www.w3.org/2005/Atom}title")
            desc_el = entry.find("description")
            if desc_el is None:
                desc_el = entry.find("summary")
            if desc_el is None:
                desc_el = entry.find("{http://www.w3.org/2005/Atom}summary")

            title_txt = _clean_html_text(title_el.text if title_el is not None and title_el.text else "")
            desc_txt = _clean_html_text(desc_el.text if desc_el is not None and desc_el.text else "")
            if title_txt:
                line = f"[{feed_name}] {title_txt}"
                if desc_txt and desc_txt != title_txt:
                    line += f" — {desc_txt[:150]}"
                items.append(line[:280])
    except Exception as e:
        print(f"RSS fetch error ({feed_name}): {e}")
    return items


def _search_tavily_domains(query: str, domains: list[str], max_results: int = 5) -> list[str]:
    """Trusted domain list ဖြင့် Tavily search လုပ်သည်။"""
    if not tavily_client:
        return []
    out = []
    try:
        res = tavily_client.search(
            query=query,
            include_domains=domains,
            max_results=max_results,
            search_depth="basic",
        )
        for r in (res.get("results") or []):
            title = (r.get("title") or "").strip()
            content = re.sub(r"\s+", " ", (r.get("content") or "").strip())
            url = (r.get("url") or "").strip()
            if title or content:
                out.append(f"[Web] {title}: {content[:180]} ({url})")
    except Exception as e:
        print(f"Tavily domain search error: {e}")
    return out


def _collect_trusted_news_bundle(scope: str = "all", topic: str | None = None) -> str:
    """ပြည်တွင်း / နိုင်ငံတကာ သတင်းအရင်းအမြစ်များ (TG Channels + RSS + Trusted Domains) စုစည်းသည်။"""
    sections = []
    q_local = topic or "Myanmar news today"
    q_intl = topic or "world international news today"

    if scope in ("all", "local"):
        local_items = []
        for label, ch in TELEGRAM_NEWS_CHANNELS:
            local_items.extend(_fetch_telegram_channel_posts(ch, label, limit=4))
        for fname, furl in LOCAL_RSS_FEEDS:
            local_items.extend(_fetch_rss_headlines(fname, furl, limit=4))
        local_items.extend(_search_tavily_domains(q_local, LOCAL_TRUSTED_DOMAINS, max_results=5))
        if local_items:
            sections.append("=== ပြည်တွင်း သတင်းရင်းမြစ်များ ===\n" + "\n".join(local_items[:22]))

    if scope in ("all", "intl"):
        intl_items = []
        for fname, furl in INTL_RSS_FEEDS:
            intl_items.extend(_fetch_rss_headlines(fname, furl, limit=4))
        intl_items.extend(_search_tavily_domains(q_intl, INTL_TRUSTED_DOMAINS, max_results=5))
        if intl_items:
            sections.append("=== နိုင်ငံတကာ သတင်းရင်းမြစ်များ ===\n" + "\n".join(intl_items[:18]))

    return "\n\n".join(sections)


def handle_news_command(user_text: str) -> str:
    """/news command ကို ယုံကြည်စိတ်ချရသော သတင်းရင်းမြစ်များမှ စုစည်း၍ MMT အချိန်ဖြင့် အနှစ်ချုပ်ပေးသည်။"""
    lower = (user_text or "").lower()
    if any(k in lower for k in ["local", "ပြည်တွင်း", "မြန်မာ"]):
        scope = "local"
    elif any(k in lower for k in ["intl", "world", "international", "နိုင်ငံတကာ", "ကမ္ဘာ"]):
        scope = "intl"
    else:
        scope = "all"

    parts = (user_text or "").strip().split(maxsplit=1)
    topic = parts[1].strip() if len(parts) > 1 else None
    if topic and topic.lower() in {"local", "intl", "world", "international", "ပြည်တွင်း", "နိုင်ငံတကာ"}:
        topic = None

    cache_key = f"news:{scope}:{(topic or '').lower()}"
    cached = _get_cached_news(cache_key)
    if cached:
        return cached

    bundle = _collect_trusted_news_bundle(scope=scope, topic=topic)
    if not bundle:
        return "လောလောဆယ် သတင်းရင်းမြစ်များမှ သတင်းများ ရယူ၍ မရသေးပါဘူးရှင်၊ ခဏနေ ထပ်စမ်းကြည့်ပေးပါ"

    now_mm = _now_mmt()
    now_str = now_mm.strftime(f"%Y-%m-%d ({MYANMAR_WEEKDAYS[now_mm.weekday()]}) %H:%M MMT (+06:30)")
    prompt = f"""
သင်သည် 'သင်ဇာ (Thinzar)' အမည်ရှိ မြန်မာမိန်းကလေးဟန် ကိုယ်ပိုင် AI Assistant ဖြစ်သည်။
အချိန်: {now_str}
အောက်ပါ ယုံကြည်စိတ်ချရသော ပြည်တွင်း/နိုင်ငံတကာ သတင်းရင်းမြစ်များမှ ကောက်နုတ်ချက်များကို အခြေခံ၍
သတင်းအနှစ်ချုပ်ကို မြန်မာဘာသာဖြင့် ရှင်းရှင်းလင်းလင်း စုစည်းတင်ပြပါ။

စည်းမျဉ်းများ:
1. ဖော်ပြထားသော သတင်းရင်းမြစ်များထဲမှ အချက်အလက်များကိုသာ ယုတ္တိရှိရှိ ဆက်စပ်ခွဲခြမ်း၍ အခြေခံပါ။
2. [Verified], [Deduced], [Unverified] စသည့် tag များ လုံးဝ မထည့်ပါနှင့်။ အချက်အလက် မသေချာလျှင် သဘာဝကျကျ ရှင်းပြပါ။
3. ပြည်တွင်းသတင်း နှင့် နိုင်ငံတကာသတင်း ခေါင်းစဉ်ခွဲများဖြင့် သပ်သပ်ရပ်ရပ် ရေးပါ (သက်ဆိုင်ရာ scope အလိုက်)။
4. ဂဏန်း၊ အချိန်၊ ရလဒ်၊ နှိုင်းယှဉ်ချက်နှင့် အကျိုးဆက် ယုတ္တိ ရှေ့နောက် ကိုက်ညီအောင် ဖြေပါ။
5. 'မောင်' ဟု လုံးဝ မသုံးပါနှင့်။ သဘာဝကျသော သင်ဇာဟန်ဖြင့် ရေးပါ။

News Raw Bundle:
{bundle[:14000]}
"""
    result = smart_polish_reply(user_text, call_ai_with_3tier_fallback(prompt, use_google_search=True))
    if result and "ခဏအလုပ်များနေပါတယ်" not in result:
        _set_cached_news(cache_key, result)
    return result


# --- Hybrid Search (Tavily + Google Search Grounding) ---
def _is_live_or_time_sensitive_query(query: str) -> bool:
    q = (query or "").lower()
    cur_year = str(_now_mmt().year)
    keywords = [
        "news", "သတင်း", "score", "match", "schedule", "fixture", "result", "ပွဲ", "ရလဒ်", "အချိန်ဇယား",
        "price", "rate", "exchange", "gold", "weather", "stock", "crypto", "ဈေး", "ငွေလဲ", "ရာသီဥတု",
        "today", "tonight", "tomorrow", "latest", "current", "live", cur_year, "ယနေ့", "ဒီနေ့", "မနက်ဖြန်",
        "လက်ရှိ", "နောက်ဆုံး", "ဘယ်တော့", "ဘယ်နေ့", "ဘယ်အချိန်"
    ]
    return any(k in q for k in keywords)


def _fetch_wikipedia_summary(query: str, lang: str = "en", timeout_sec: float = 4.0) -> str:
    """Wikipedia REST summary API မှ အကျဉ်းချုပ် အချက်အလက်ကို ဆွဲယူသည်။"""
    q = (query or "").strip()
    if not q:
        return ""
    encoded = urllib.parse.quote(q)
    url = f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{encoded}"
    headers = {"User-Agent": "ThinzarAssistantBot/1.0"}
    try:
        resp = requests.get(url, headers=headers, timeout=timeout_sec)
        if resp.status_code != 200:
            return ""
        data = resp.json()
        if data.get("type") == "disambiguation":
            return ""
        extract = re.sub(r"\s+", " ", (data.get("extract") or "").strip())
        title = (data.get("title") or q).strip()
        if extract:
            return f"[Wikipedia ({lang}) - {title}]: {extract[:600]}"
    except Exception as e:
        print(f"Wikipedia summary fetch error ({lang}, {q}): {e}")
    return ""


def _collect_wikipedia_context(user_query: str, english_query: str | None = None) -> str:
    """Live/time-sensitive မဟုတ်သော factual query များအတွက် Wikipedia summary ကို စုစည်းသည်။"""
    if _is_live_or_time_sensitive_query(f"{user_query} {english_query or ''}"):
        return ""

    blocks: list[str] = []
    seen_extracts: set[str] = set()

    candidates: list[tuple[str, str]] = []
    if english_query and english_query.strip():
        candidates.append((english_query.strip(), "en"))
    if re.search(r"[A-Za-z]{2,}", user_query or ""):
        candidates.append((user_query.strip(), "en"))
    if re.search(r"[\u1000-\u109F]{2,}", user_query or ""):
        candidates.append((user_query.strip(), "my"))

    for q_str, lang in candidates[:3]:
        summary = _fetch_wikipedia_summary(q_str, lang=lang)
        if summary:
            key = summary.lower()
            if key not in seen_extracts:
                seen_extracts.add(key)
                blocks.append(summary)
        if len(blocks) >= 2:
            break

    return "\n".join(blocks)


def _tavily_search_summary(query: str, max_results: int = 5) -> str:
    if not tavily_client or not query:
        return ""
    try:
        res = tavily_client.search(
            query=query,
            max_results=max_results,
            search_depth="advanced" if _is_live_or_time_sensitive_query(query) else "basic",
        )
        lines = []
        for idx, r in enumerate((res.get("results") or [])[:max_results], start=1):
            title = (r.get("title") or "").strip()
            snippet = re.sub(r"\s+", " ", (r.get("content") or "").strip())
            url = (r.get("url") or "").strip()
            lines.append(f"{idx}. {title} — {snippet[:260]} (Source: {url})")
        return "\n".join(lines)
    except Exception as e:
        print(f"Tavily search error: {e}")
        return ""


def perform_hybrid_web_search(user_query: str, english_query: str | None = None, history_ctx: str = "") -> str:
    """Tavily Web Search + Google Search Grounding ကို MMT (Asia/Yangon) Date/Time ဖြင့် ပေါင်းစပ်၍ အဖြေထုတ်သည်။"""
    now_mm = _now_mmt()
    now_str = now_mm.strftime(f"%Y-%m-%d ({MYANMAR_WEEKDAYS[now_mm.weekday()]}) %H:%M MMT (+06:30)")

    tavily_blocks = []
    q1 = _tavily_search_summary(user_query, max_results=5)
    if q1:
        tavily_blocks.append(f"[Query 1: {user_query}]\n{q1}")
    if english_query and english_query.strip().lower() != user_query.strip().lower():
        q2 = _tavily_search_summary(english_query.strip(), max_results=5)
        if q2:
            tavily_blocks.append(f"[Query 2: {english_query.strip()}]\n{q2}")

        tavily_text = "\n\n".join(tavily_blocks)
        wiki_text = _collect_wikipedia_context(user_query, english_query=english_query)

        prompt = f"""
    သင်သည် 'သင်ဇာ (Thinzar)' အမည်ရှိ မြန်မာမိန်းကလေးဟန် ကိုယ်ပိုင် AI Assistant ဖြစ်သည်။
    လက်ရှိ အချိန်: {now_str}

    Recent Context:
    {history_ctx[-1200:] if history_ctx else "None"}

    User Question: {user_query}
    English Search Helper Query: {english_query or "N/A"}

    Tavily Search Results:
    {tavily_text or "No Tavily results returned."}

    Wikipedia Summary Reference:
    {wiki_text or "No Wikipedia summary used."}

    ညွှန်ကြားချက်များ:
    1. Google Search grounding၊ အထက်ပါ Tavily search results နှင့် Wikipedia summary reference (ရှိလျှင်) တို့ကို ပေါင်းစပ်၍ ယုတ္တိရှိရှိ ခွဲခြမ်းစိတ်ဖြာပြီး အမှန်ကန်ဆုံး၊ နောက်ဆုံးအခြေအနေနှင့် အကိုက်ညီဆုံး အဖြေကို မြန်မာဘာသာဖြင့် ပြန်ဖြေပါ။
2. [Verified], [Deduced], [Unverified] စသည့် tag များ လုံးဝ မထည့်ပါနှင့်။ ရလဒ်၊ ဂဏန်း၊ အနိုင်/အရှုံး/သရေ၊ ရက်စွဲ နှင့် နှိုင်းယှဉ်ချက်များ ရှေ့နောက် ကိုက်ညီမှု ရှိမရှိ ကိုယ်တိုင် သေချာစစ်ဆေးပြီး ဖြေပါ။
3. အချက်အလက် မသေချာပါက မသေချာကြောင်း သဘာဝကျကျ ပွင့်ပွင့်လင်းလင်း ရှင်းပြပါ (မခန့်မှန်းလုပ်ကြံပါနှင့်)။
4. 'မောင်' ဟု လုံးဝ မသုံးပါနှင့်။ သဘာဝကျသော သင်ဇာဟန်ဖြင့် ဖြေပါ။
"""
    raw_reply = call_ai_with_3tier_fallback(prompt, use_google_search=True)
    return smart_polish_reply(user_query, raw_reply)





















