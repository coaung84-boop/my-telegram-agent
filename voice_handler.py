import os
import re
import io
import json
import time
import asyncio
import tempfile
from datetime import datetime, timedelta, timezone
import edge_tts
from gtts import gTTS
from google.genai import types
from telegram import Update
from telegram.ext import ContextTypes

from config import ADMIN_USER_ID
from ai_engine import gemini_client, groq_client, call_ai_with_3tier_fallback
from memory_manager import save_chat_message, recall_relevant_history, evolve_user_profile
from task_manager import (
    get_myanmar_calendar_context,
    smart_route_and_parse,
    handle_task_intent,
)
from group_news_search import get_available_group_names, handle_group_query, perform_hybrid_web_search

MM_TZ = timezone(timedelta(hours=6, minutes=30))
CLARIFICATION_TTL_SEC = 120.0

# Per-user voice tone/intent profile, pending clarification & duplicate guard
_VOICE_PROFILES: dict[int, list[dict]] = {}
_PENDING_VOICE_CLARIFICATION: dict[int, dict] = {}
_RECENT_VOICE_MSG_IDS: dict[int, list[int]] = {}

CONFIRM_WORDS = {
    "ဟုတ်", "ဟုတ်တယ်", "ဟုတ်ပါတယ်", "ဟုတ်ကဲ့", "မှန်တယ်", "မှန်ပါတယ်",
    "အင်း", "အေး", "အဲဒါပဲ", "yes", "yeah", "yep", "ok", "okay", "sure",
}
DENY_WORDS = {
    "မဟုတ်", "မဟုတ်ဘူး", "မဟုတ်ပါဘူး", "မဟုတ်သေးဘူး", "မှားတယ်", "မှားနေတယ်",
    "no", "nope", "not that", "wrong",
}

_LETTER_SPOKEN_MM: dict[str, str] = {
    "A": "အေ", "B": "ဘီ", "C": "စီ", "D": "ဒီ", "E": "အီး",
    "F": "အက်ဖ်", "G": "ဂျီ", "H": "အိတ်ချ်", "I": "အိုင်", "J": "ဂျေ",
    "K": "ကေ", "L": "အယ်လ်", "M": "အမ်", "N": "အန်", "O": "အို",
    "P": "ပီ", "Q": "ကျူ", "R": "အာ", "S": "အက်စ်", "T": "တီ",
    "U": "ယူ", "V": "ဗီ", "W": "ဒဗလျူ", "X": "အိတ်စ်", "Y": "ဝိုင်",
    "Z": "ဇက်",
}

_SPOKEN_ENGLISH_WORDS_MM: dict[str, str] = {
    "gold": "ဂိုးလ်",
    "live": "လိုက်ဖ်",
    "crypto": "ခရစ်ပတို",
    "cryptocurrency": "ခရစ်ပတိုကရန်စီ",
    "token": "တိုကင်",
    "reminder": "ရီမိုင်ဒါ",
    "remind": "ရီမိုင်း",
    "task": "တပ်စ်",
    "tasks": "တပ်စ်တွေ",
    "news": "နယူးစ်",
    "online": "အွန်လိုင်း",
    "data": "ဒေတာ",
    "update": "အပ်ဒိတ်",
    "updates": "အပ်ဒိတ်တွေ",
    "price": "ဈေး",
    "prices": "ဈေးတွေ",
    "gram": "ဂရမ်",
    "ounce": "အောင်စ",
    "kilogram": "ကီလိုဂရမ်",
    "mmk": "ကျပ်",
    "usd": "ဒေါ်လာ",
    "ai": "အေ အိုင်",
    "setlive": "ဆက်လိုက်ဖ်",
    "coingecko": "ကွိုင်းဂက်ကို",
    "egcurrency": "အီးဂျီ ကရန်စီ",
    "goldpricez": "ဂိုးလ်ပရိုက်ဇ်",
    "150currency": "ဝမ်းဖိုက်တီး ကရန်စီ",
}


def _classify_confirmation(text: str) -> str:
    """Return 'confirm', 'deny', or 'other'."""
    cleaned = (text or "").strip().lower().rstrip("။.!?")
    if not cleaned:
        return "other"
    if cleaned in CONFIRM_WORDS or any(cleaned.startswith(w + " ") for w in CONFIRM_WORDS):
        return "confirm"
    if cleaned in DENY_WORDS or any(cleaned.startswith(w + " ") for w in DENY_WORDS):
        return "deny"
    return "other"


def _is_followup_reference(text: str) -> bool:
    s = (text or "").strip().lower()
    markers = [
        "အဲဒါ", "အဲဒီ", "ခုနက", "နောက်ထပ်", "ဆက်ပြော", "ဘယ်ချိန်", "အဲဒီကိစ္စ",
        "that", "it", "earlier", "more", "continue",
    ]
    return any(m in s for m in markers)


def _looks_unclear_or_ambiguous_transcript(text: str, duration_sec: int | float | None = None) -> bool:
    """အသံအရမ်းတိုတာ၊ စကားလုံးမပီတာ သို့မဟုတ် အသံထွက်ဆင်တူ/အဓိပ္ပာယ်ကွဲလွဲနိုင်တာတွေကို ဖမ်းပေးသည်။"""
    s = re.sub(r"\s+", " ", (text or "").strip())
    if not s:
        return True
    compact = re.sub(r"[^\w\u1000-\u109F]+", "", s)
    if len(compact) <= 2:
        return True
    if duration_sec is not None and duration_sec <= 1 and len(compact) <= 4:
        return True
    unclear_patterns = (
        "ဘလားဘလား", "ဘလာဘလာ", "blah", "umm", "uhh", "အင်းအင်း", "ဟိုဟာ",
    )
    if any(p in s.lower() for p in unclear_patterns) and len(compact) <= 10:
        return True
    return False


def _select_relevant_voice_history(
    user_id: int,
    transcript_text: str,
    meaning_hint: str = "",
    is_unclear: bool = False,
    recent_limit: int = 4,
    search_limit: int = 4,
    max_chars: int = 450,
) -> str:
    """ရှင်းတဲ့ voice တွေမှာ ဆက်စပ်မှုရှိတဲ့ history ကိုသာ code နဲ့ limit လုပ်ပြီး ပြန်ပေးသည်။"""
    if is_unclear or not (transcript_text or "").strip():
        return ""

    query_str = f"{transcript_text} {meaning_hint}".strip()
    raw_hist = (
        recall_relevant_history(user_id, query_str, recent_limit=recent_limit, search_limit=search_limit) or ""
    ).strip()
    if not raw_hist:
        return ""

    if _is_followup_reference(transcript_text) and not _is_new_command_or_task(transcript_text):
        return raw_hist[-max_chars:].strip()

    stop_words = {
        "သင်ဇာ", "ပြော", "ပေး", "ပါ", "ရှင်", "နော်", "လား", "လဲ", "ဘာ", "ကို", "က",
        "အကြောင်း", "နဲ့", "နှင့်", "ဟုတ်", "ရှိ", "မယ်", "တယ်",
    }
    tokens = [
        tok.lower()
        for tok in re.findall(r"[\w\u1000-\u109F]{2,}", transcript_text)
        if tok.lower() not in stop_words
    ]
    if not tokens:
        return ""

    matched_lines: list[str] = []
    for line in raw_hist.splitlines():
        ln = line.strip()
        if not ln:
            continue
        ln_low = ln.lower()
        if any(tok in ln_low for tok in tokens):
            matched_lines.append(ln)

    if not matched_lines:
        return ""

    selected = "\n".join(matched_lines[-3:]).strip()
    return selected[-max_chars:].strip()


def _is_new_command_or_task(text: str) -> bool:
    s = (text or "").strip().lower()
    markers = [
        "remind", "reminder", "မှတ်ထား", "မှတ်ပေး", "ဖုန်း", "call",
        "မနက်ဖြန်", "ဒီနေ့", "နောက်", "မိနစ်", "နာရီ",
    ]
    return any(m in s for m in markers)


def _has_thinzar_wakeup(text: str) -> bool:
    s = (text or "").strip()
    return bool(re.search(r"(?:သင်ဇာ|သင်ဇာ့)", s))


def _search_deep_history_with_ai(
    user_id: int,
    transcript_text: str,
    meaning_hint: str = "",
    max_chars: int = 500,
) -> str:
    """Recent အပြင်ဘက်ရောက်နေတဲ့ မှတ်တမ်းဟောင်းတွေထဲက မေးခွန်းနဲ့ တိုက်ရိုက်သက်ဆိုင်တာကို AI call တစ်ခုနဲ့ ရှာသည်။"""
    query_str = f"{transcript_text} {meaning_hint}".strip()
    deep_raw = (
        recall_relevant_history(user_id, query_str, recent_limit=12, search_limit=14) or ""
    ).strip()
    if not deep_raw:
        return ""

    trimmed_pool = deep_raw[-3200:]
    prompt = (
        "အောက်ပါ မှတ်တမ်းဟောင်းများထဲမှ လက်ရှိမေးခွန်း/စကားနှင့် တိုက်ရိုက်သက်ဆိုင်ပြီး "
        "အဖြေပေးရန် အမှန်တကယ်လိုအပ်သော အချက်အလက်အတိုချုပ်ကိုသာ ထုတ်ပေးပါ။\n"
        "သက်ဆိုင်မှု မရှိပါက 'NONE' ဟုသာ ပြန်ဖြေပါ။ ကိုယ့်ဘာသာ မှန်းဆမထည့်ပါနှင့်။\n\n"
        f"Current Voice Query: \"{transcript_text}\"\n"
        f"Meaning Hint: \"{meaning_hint}\"\n\n"
        f"History Pool:\n{trimmed_pool}"
    )
    try:
        ans = (call_ai_with_3tier_fallback(prompt) or "").strip()
        if not ans or ans.upper() == "NONE":
            return ""
        return re.sub(r"\s+", " ", ans)[:max_chars].strip()
    except Exception as e:
        print(f"[Deep History AI Lookup Error]: {e}")
        return ""


def _trim_for_natural_speech(text: str, max_chars: int = 1800) -> str:
    """စာကြောင်း ၃–၅ ကြောင်း အတင်းမဖြတ်ဘဲ အရမ်းရှည်လွန်းလို့ ဖြတ်လိုက်ရမှသာ စာထဲမှာ ဆက်ဖတ်ရန် ညွှန်းပေးသည်။"""
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if not cleaned:
        return ""

    if len(cleaned) <= max_chars:
        return cleaned

    closing = "အပြည့်အစုံကို စာထဲမှာ ဆက်လက်ဖတ်ရှုပေးပါရှင်။"
    cut_zone = cleaned[:max_chars]
    m = re.search(r"^.*(?:။|[!?])", cut_zone)
    base_part = m.group(0).strip() if (m and len(m.group(0).strip()) >= 120) else (cut_zone.rsplit(" ", 1)[0].strip() + "။")
    base_part = base_part.rstrip("။!? ").strip()
    if "စာထဲမှာ ဆက်လက်ဖတ်ရှု" in base_part:
        return f"{base_part}။"
    return f"{base_part}။ {closing}"


def _is_duplicate_voice_update(user_id: int, message_id: int | None) -> bool:
    if not message_id:
        return False
    seen = _RECENT_VOICE_MSG_IDS.setdefault(user_id, [])
    if message_id in seen:
        return True
    seen.append(message_id)
    if len(seen) > 40:
        del seen[:-40]
    return False


def _deduplicate_reply_text(text: str) -> str:
    """စာ reply ထဲမှာ မတော်တဆ ထပ်နေတဲ့ စာပိုဒ်/စာကြောင်းတူတွေ ပါလာရင် ရှင်းထုတ်ပေးသည်။"""
    if not text:
        return ""
    text = re.sub(r"\s*\[(?:Verified|Deduced|Unverified)\]\s*", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"[ \t]+([။၊,.!?])", r"\1", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    cleaned = re.sub(r"\n{3,}", "\n\n", text.strip())
    paragraphs = cleaned.split("\n\n")
    unique_paras: list[str] = []
    seen_para_keys: set[str] = set()

    for para in paragraphs:
        p_norm = re.sub(r"\s+", " ", para).strip()
        if not p_norm:
            continue
        key = re.sub(r"[^\w\u1000-\u109F]+", "", p_norm).lower()
        if key and key in seen_para_keys:
            continue
        if key:
            seen_para_keys.add(key)

        lines = para.splitlines()
        unique_lines: list[str] = []
        seen_line_keys: set[str] = set()
        for ln in lines:
            ln_norm = re.sub(r"\s+", " ", ln).strip()
            if not ln_norm:
                unique_lines.append(ln)
                continue
            l_key = re.sub(r"[^\w\u1000-\u109F]+", "", ln_norm).lower()
            if len(l_key) >= 12 and l_key in seen_line_keys:
                continue
            if len(l_key) >= 12:
                seen_line_keys.add(l_key)
            unique_lines.append(ln)

        unique_paras.append("\n".join(unique_lines).strip())

    return "\n\n".join([p for p in unique_paras if p]).strip()


def _humanize_english_for_burmese_speech(text: str) -> str:
    """မြန်မာစကားပြောထဲ ပါလာတဲ့ English စကားလုံး/ဂဏန်းတွဲ/ရင်းမြစ်နာမည်တွေကို သဘာဝကျကျ ညှိပေးသည့် helper။"""
    if not text:
        return ""

    s = text

    # Strip hard-to-pronounce source/website parentheticals & domains in spoken prose
    s = re.sub(
        r"\(\s*(?:EgCurrency|goldpricez|150currency|setlive|Coingecko|GoldRate24\.com|MoneyCurrencyConverter\.com|NewsNow)[^)]*\)",
        "",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        r"\b(?:EgCurrency|goldpricez|150currency|setlive|Coingecko|GoldRate24\.com|MoneyCurrencyConverter\.com|NewsNow)\b",
        "",
        s,
        flags=re.IGNORECASE,
    )

    # Karat / number-letter common spoken forms (e.g., 24K -> ၂၄ ကေ)
    s = re.sub(r"\b(\d+)\s*[Kk]\b", r"\1 ကေ", s)

    def _repl_word(match: re.Match) -> str:
        token = match.group(0)
        low = token.lower()
        if low in _SPOKEN_ENGLISH_WORDS_MM:
            return f" {_SPOKEN_ENGLISH_WORDS_MM[low]} "
        if re.fullmatch(r"[A-Z]{2,6}", token):
            spelled = " ".join(_LETTER_SPOKEN_MM.get(ch, ch) for ch in token)
            return f" {spelled} "
        return f" {token} "

    s = re.sub(r"\b[A-Za-z][A-Za-z0-9]{1,24}\b", _repl_word, s)
    s = re.sub(r"\s+([။၊,.!?])", r"\1", s)
    s = re.sub(r"\s{2,}", " ", s)
    return s.strip()


def _expand_uppercase_acronyms_for_speech(text: str) -> str:
    return _humanize_english_for_burmese_speech(text)


def _number_to_mm_words(n: int) -> str:
    units = {
        0: "သုည", 1: "တစ်", 2: "နှစ်", 3: "သုံး", 4: "လေး",
        5: "ငါး", 6: "ခြောက်", 7: "ခုနစ်", 8: "ရှစ်", 9: "ကိုး",
    }
    if n < 10:
        return units[n]
    if n == 10:
        return "တစ်ဆယ်"
    if n < 20:
        return f"ဆယ့်{units[n % 10]}"
    tens = {
        2: "နှစ်ဆယ်", 3: "သုံးဆယ်", 4: "လေးဆယ်", 5: "ငါးဆယ်",
        6: "ခြောက်ဆယ်", 7: "ခုနစ်ဆယ်", 8: "ရှစ်ဆယ်", 9: "ကိုးဆယ်",
    }
    rem = n % 10
    return f"{tens[n // 10]}{units[rem]}" if rem else tens[n // 10]


def _humanize_time_phrase(h: int, m: int) -> str:
    if 5 <= h < 12:
        period = "မနက် "
        disp_h = h
    elif h == 12:
        period = "နေ့လယ် "
        disp_h = 12
    elif 12 < h < 19:
        period = "ညနေ "
        disp_h = h - 12
    else:
        period = "ည "
        disp_h = h - 12 if h > 12 else h

    h_w = _number_to_mm_words(disp_h)
    if m == 0:
        return f"{period}{h_w}နာရီ"
    if m == 30:
        return f"{period}{h_w}နာရီခွဲ"
    return f"{period}{h_w}နာရီ {_number_to_mm_words(m)}မိနစ်"


def _humanize_dates_and_times_for_speech(text: str) -> str:
    now_mm = datetime.now(MM_TZ)
    today_d = now_mm.date()
    tmr_d = (now_mm + timedelta(days=1)).date()

    def _repl_dt(match):
        y_str, m_str, d_str, h_str, min_str = match.groups()
        h, m = int(h_str), int(min_str)
        time_sp = _humanize_time_phrase(h, m)
        if y_str and m_str and d_str:
            try:
                d_obj = datetime(int(y_str), int(m_str), int(d_str)).date()
                if d_obj == today_d:
                    return f"ဒီနေ့ {time_sp}"
                if d_obj == tmr_d:
                    return f"မနက်ဖြန် {time_sp}"
                return f"{_number_to_mm_words(d_obj.day)}ရက်နေ့ {time_sp}"
            except Exception:
                return time_sp
        return time_sp

    text = re.sub(
        r"(?:\b(\d{4})-(\d{1,2})-(\d{1,2})\b\s+)?\b(\d{1,2}):(\d{2})\b",
        _repl_dt,
        text,
    )
    text = re.sub(r"\b(19|20)\d{2}-\d{1,2}-\d{1,2}\b", "", text)
    text = re.sub(r"·\s*မြန်မာ\s*\d+\s*ခု.*$", "", text, flags=re.MULTILINE)
    text = re.sub(
        r"\(\s*(?:တနင်္လာနေ့|အင်္ဂါနေ့|ဗုဒ္ဓဟူးနေ့|ကြာသပတေးနေ့|သောကြာနေ့|စနေနေ့|တနင်္ဂနွေနေ့)\s*\)",
        "",
        text,
    )
    return text


def _normalize_mm_spelling_and_voice(text: str) -> str:
    """စာလုံးသတ်ပုံကို အတင်းမပြင်ဘဲ tag/spacing နဲ့ သင်ဇာ့အသုံးအနှုန်းကို ညင်သာစွာ ညှိပေးသည်။"""
    if not text:
        return ""
    s = text.strip()
    s = re.sub(r"\[(?:Verified|Deduced|Unverified)\]", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\[meta:[^\]]*\]", "", s)
    s = re.sub(r"\bကျွန်တော့်\b", "သင်ဇာ့", s)
    s = re.sub(r"\bကျွန်တော်\b", "သင်ဇာ", s)
    s = re.sub(r"\s+([။၊,.!?])", r"\1", s)
    s = re.sub(r"([။!?]){2,}", r"\1", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _normalize_heard_transcript(text: str) -> str:
    """STT မှာ အသံထွက်ဆင်တူ မှားကြားနိုင်တာတွေကို ဆိုလိုရင်းအတိုင်း ညှိပေးသည်။"""
    if not text:
        return ""
    s = text.strip()
    s = re.sub(r"(?:တင်ဇာ|တင်စာ|သင်စာ|သင်ဇာ့)", lambda m: "သင်ဇာ" if m.group(0) != "သင်ဇာ့" else "သင်ဇာ့", s)
    s = re.sub(r"\bရီမိုင်ဒါ\b", "reminder", s, flags=re.IGNORECASE)
    s = re.sub(r"\bတပ်စ်\b", "task", s, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", s).strip()


def _to_spoken_chat_prose(raw_text: str) -> str:
    base_clean = re.sub(r"https?://\S+", "", raw_text)
    base_clean = re.sub(r"\[[^\]]+\]\([^\)]+\)", "", base_clean)
    base_clean = re.sub(r"\[(Verified|Deduced|Unverified)\]", "", base_clean, flags=re.IGNORECASE)
    base_clean = re.sub(
        r"\(\s*(?:EgCurrency|goldpricez|150currency|setlive|Coingecko|NewsNow|BBC|Al Jazeera|RFA)[^)]*\)",
        "",
        base_clean,
        flags=re.IGNORECASE,
    )
    base_clean = re.sub(
        r"\b(?:EgCurrency|goldpricez|150currency|setlive|Coingecko|NewsNow)\b",
        "ရင်းမြစ်တစ်ခု",
        base_clean,
        flags=re.IGNORECASE,
    )
    base_clean = re.sub(
        r"[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF]",
        " ",
        base_clean,
    )
    base_clean = re.sub(r"[*_`~#>\-]+", " ", base_clean)

    text = _humanize_dates_and_times_for_speech(base_clean)
    text = re.sub(r"(?im)^\s*[-•*]+\s*key\s*point\s*:\s*", "အဓိက ကတော့ ", text)
    text = re.sub(r"(?im)^\s*အကြံပြုချက်\s*:\s*", "သင်ဇာ့အနေနဲ့ ပြောရရင်တော့ ", text)
    text = re.sub(r"(?im)^\s*\d+[\.\)]\s*", "", text)
    text = re.sub(r"(?m)^\s*[-•*]+\s*", "", text)

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    spoken_lines: list[str] = []
    for ln in lines:
        ln = re.sub(r"\s*:\s*", "၊ ", ln)
        ln = re.sub(r"\s+", " ", ln).strip()
        if not ln:
            continue
        if not ln.endswith(("။", "၊", "!", "?")):
            ln = f"{ln}။"
        spoken_lines.append(ln)

    combined = " ".join(spoken_lines)
    combined = re.sub(r"\s+", " ", combined).strip()
    return _trim_for_natural_speech(combined, max_chars=1000)

def _build_conversational_speech(reply_text: str) -> str:
    if not reply_text:
        return ""

    raw = reply_text.strip()

    if "မှတ်ထားလိုက်ပါပြီ" in raw:
        m_title = re.search(r'[“"]([^”"]+)[”"]\s*မှတ်ထားလိုက်ပါပြီ', raw)
        title_clean = (m_title.group(1) if m_title else "").strip()
        if title_clean and title_clean.lower() not in {"er ပေးရန်", "reminder ပေးရန်", "remind ပေးရန်"}:
            spoken = f"ဟုတ်ကဲ့ရှင်၊ {title_clean} ကို မှတ်ထားလိုက်ပါပြီနော်။ အချိန်ရောက်ရင် သင်ဇာ သတိပေးပါမယ်ရှင်။"
        else:
            spoken = "ဟုတ်ကဲ့ရှင်၊ သတိပေးဖို့ မှတ်ထားလိုက်ပါပြီနော်။ အချိန်ရောက်ရင် သင်ဇာ သတိပေးပါမယ်ရှင်။"
        return _expand_uppercase_acronyms_for_speech(spoken)

    prose = _to_spoken_chat_prose(raw)
    return _expand_uppercase_acronyms_for_speech(prose)


def _resolve_audio_extension_and_mime(voice_obj, is_voice_note: bool) -> tuple[str, str]:
    fname = (getattr(voice_obj, "file_name", None) or "").lower()
    mime = (getattr(voice_obj, "mime_type", None) or "").lower()

    ext_map = {
        ".ogg": (".ogg", "audio/ogg"),
        ".oga": (".oga", "audio/ogg"),
        ".mp3": (".mp3", "audio/mpeg"),
        ".m4a": (".m4a", "audio/mp4"),
        ".mp4": (".mp4", "audio/mp4"),
        ".wav": (".wav", "audio/wav"),
        ".webm": (".webm", "audio/webm"),
    }
    for k, v in ext_map.items():
        if fname.endswith(k):
            return v

    if "mpeg" in mime or "mp3" in mime:
        return ".mp3", "audio/mpeg"
    if "mp4" in mime or "m4a" in mime or "aac" in mime:
        return ".m4a", "audio/mp4"
    if "wav" in mime:
        return ".wav", "audio/wav"
    if "webm" in mime:
        return ".webm", "audio/webm"
    return (".ogg", "audio/ogg") if is_voice_note else (".mp3", "audio/mpeg")


def _refine_transcript_with_context(
    raw_transcript: str,
    tone: str,
    recent_context: str = "",
    available_groups: list[str] | None = None,
) -> tuple[str, str, str]:
    """Extra AI call မခေါ်ဘဲ fast rule/normalizer ဖြင့် transcript ကို ချက်ချင်း ညှိပေးသည်။"""
    cleaned = _normalize_heard_transcript(raw_transcript)
    if not cleaned:
        return "", tone, ""
    return cleaned, "GENERAL", cleaned


def transcribe_and_analyze_voice(
    audio_bytes: bytes,
    mime_type: str = "audio/ogg",
    filename: str = "voice.ogg",
    voice_profile_ctx: str = "",
    recent_context_ctx: str = "",
    available_groups: list[str] | None = None,
) -> dict:
    transcript = ""
    tone_label = "သဘာဝကျကျ/ပုံမှန်"
    intent_hint = "GENERAL"
    ambiguous = False
    clarification_q = ""
    interpreted_meaning = ""
    groups_str = ", ".join((available_groups or [])[:15]) or "မရှိသေးပါ"

    if audio_bytes:
        audio_part = types.Part.from_bytes(data=bytes(audio_bytes), mime_type=mime_type or "audio/ogg")
        prompt = f"""
အသံဖိုင်ကို သေချာနားထောင်ပြီး ပြောသူ ပြောသည့်အတိုင်း တိတိကျကျ ခွဲခြမ်းစိတ်ဖြာပေးပါ။
လက်ရှိ မြန်မာစံတော်ချိန်: {datetime.now(MM_TZ).strftime("%Y-%m-%d %H:%M (%A)")}
အသုံးပြုနိုင်သော Group များ: {groups_str}

Follow-up Context (ပြောသူက 'အဲဒါ'၊ 'ခုနကဟာ' ဟု ဆက်စပ်ပြောမှသာ သုံးပါ):
{(recent_context_ctx or "")[-400:] or "မရှိသေးပါ"}

Return ONLY valid JSON:
{{
  "transcript": "အသံထဲမှာ အမှန်တကယ် ပြောထားသည့် စကားသား",
  "tone": "အသံနေအသံထား",
  "intent_hint": "TASK | GROUP | WEB_SEARCH | GENERAL",
  "interpreted_meaning": "ပြောထားသည့်အတိုင်း ဆိုလိုရင်း (ကိုယ့်ဘာသာ မဆွဲယူပါနဲ့)",
  "ambiguous": false,
  "clarification_question": ""
}}

Rules:
- ပြောသူ ရှင်းရှင်းလင်းလင်း ပြောထားရင် ကိုယ့်ဘာသာ အရှေ့ကဟာတွေနဲ့ ရောပြီး မဆွဲယူပါနဲ့။ ပြောသည့်အတိုင်းသာ ယူပါ။
- အသံက ဝါးနေတာ၊ ပြတ်တောက်နေတာ၊ စကားလုံးမပီတာ၊ အသံထွက်ဆင်တူ မှားကြားနိုင်ခြေရှိတာ (ဥပမာ "ချဲလ်ဆီးပွဲ" ကို "ချက်ကြီးပွဲ" လို ကြားမိတာမျိုး) သို့မဟုတ် ဘာလုပ်ချင်မှန်း မရှင်းလင်းတာ ဖြစ်ရင် ambiguous=true ထားပြီး clarification_question မှာ ယဉ်ယဉ်ကျေးကျေး ပြန်မေးပါ။
"""
        for model_name in ("gemini-3.5-flash-lite", "gemini-3.8-flash"):
            try:
                resp = gemini_client.models.generate_content(
                    model=model_name,
                    contents=[audio_part, prompt],
                    config=types.GenerateContentConfig(temperature=0.05),
                )
                raw = (resp.text or "").strip() if resp else ""
                m = re.search(r"\{.*\}", raw, re.DOTALL)
                if m:
                    parsed = json.loads(m.group(0))
                    if isinstance(parsed, dict) and parsed.get("transcript"):
                        t_clean = _normalize_heard_transcript(str(parsed["transcript"]).strip())
                        m_clean = _normalize_heard_transcript(str(parsed.get("interpreted_meaning") or "").strip())
                        tone_val = str(parsed.get("tone") or tone_label).strip()
                        intent_val = str(parsed.get("intent_hint") or intent_hint).strip().upper()
                        return {
                            "transcript": t_clean,
                            "tone": tone_val,
                            "intent_hint": intent_val,
                            "interpreted_meaning": m_clean or t_clean,
                            "ambiguous": bool(parsed.get("ambiguous", False)),
                            "clarification_question": str(parsed.get("clarification_question") or "").strip(),
                        }
                if raw and not raw.startswith("{"):
                    transcript = _normalize_heard_transcript(raw)
                    break
            except Exception as e:
                print(f"[Voice Analysis {model_name} Error]: {e}")

    if not transcript and audio_bytes:
        for model_name in ("whisper-large-v3-turbo", "whisper-large-v3"):
            try:
                bio = io.BytesIO(bytes(audio_bytes))
                bio.name = filename
                transcription = groq_client.with_options(timeout=25.0).audio.transcriptions.create(
                    file=(filename, bio, mime_type or "audio/ogg"),
                    model=model_name,
                    response_format="json",
                )
                txt = (
                    transcription
                    if isinstance(transcription, str)
                    else getattr(transcription, "text", "") or ""
                ).strip()
                if txt:
                    transcript = _normalize_heard_transcript(txt)
                    break
            except Exception as e:
                print(f"[Voice Whisper {model_name} Error]: {e}")

    if transcript:
        refined_txt, refined_intent, refined_meaning = _refine_transcript_with_context(
            transcript,
            tone_label,
            recent_context=recent_context_ctx,
            available_groups=available_groups,
        )
        transcript = refined_txt
        intent_hint = refined_intent
        interpreted_meaning = refined_meaning

    return {
        "transcript": transcript,
        "tone": tone_label,
        "intent_hint": intent_hint,
        "interpreted_meaning": interpreted_meaning or transcript,
        "ambiguous": ambiguous,
        "clarification_question": clarification_q,
    }


def _record_voice_profile(user_id: int, transcript: str, tone: str, meaning: str):
    now_str = datetime.now(MM_TZ).strftime("%m-%d %H:%M")
    entry = {
        "time": now_str,
        "tone": tone,
        "meaning": meaning or transcript[:80],
        "sample": transcript[:80],
    }
    hist = _VOICE_PROFILES.setdefault(user_id, [])
    hist.append(entry)
    if len(hist) > 12:
        del hist[:-12]

    try:
        evolve_user_profile(
            user_id,
            f"[Voice Tone: {tone}] {transcript}",
            f"[Voice Meaning Profile]: လေသံ '{tone}' ဖြင့် ပြောခဲ့သော ဆိုလိုရင်းမှာ '{meaning or transcript[:80]}' ဖြစ်သည်။",
        )
    except Exception:
        pass


def _get_voice_profile_summary(user_id: int) -> str:
    hist = _VOICE_PROFILES.get(user_id) or []
    if not hist:
        return ""
    lines = [
        f"- [{item['time']}] လေသံ: {item['tone']} | ဆိုလိုရင်း: {item['meaning']} (စကား: \"{item['sample']}\")"
        for item in hist[-4:]
    ]
    return "\n".join(lines)


def _add_burmese_intonation_cues(clause_txt: str, role: str) -> str:
    s = clause_txt.strip()
    if not s:
        return s
    if role == "lift" and not s.endswith(("၊", "။", "?", "!")):
        if re.search(r"(?:နော်|ရှင်|ပဲ|ပါ|လား|လဲ|တော့)$", s):
            return f"{s}၊"
    return s


def _split_into_expressive_clauses(spoken_text: str) -> list[tuple[str, str]]:
    raw_parts = [p.strip() for p in re.split(r"(?<=[။၊,!?])\s*", spoken_text) if p.strip()]
    clauses: list[tuple[str, str]] = []

    for part in raw_parts:
        ends_period = part.endswith(("။", "!", "?"))
        ends_comma = part.endswith(("၊", ","))
        core = re.sub(r"[။၊,!?]+$", "", part).strip()
        if not core:
            continue

        words = core.split()
        if len(words) >= 11:
            mid = len(words) // 2
            left = " ".join(words[:mid]).strip()
            right = " ".join(words[mid:]).strip()
            if left:
                clauses.append((_add_burmese_intonation_cues(left, "lift"), "lift"))
            if right:
                clauses.append((_add_burmese_intonation_cues(right, "settle" if ends_period else "mid"), "settle" if ends_period else "mid"))
        else:
            role = "settle" if ends_period else ("lift" if ends_comma else "mid")
            clauses.append((_add_burmese_intonation_cues(core, role), role))

    return clauses or [(spoken_text, "mid")]


async def _render_expressive_edge_tts(spoken_text: str, out_path: str) -> bool:
    clauses = _split_into_expressive_clauses(spoken_text)

    lift_cycle = [
        ("+12Hz", "+21%", 0.03),
        ("+14Hz", "+23%", 0.03),
        ("+11Hz", "+20%", 0.04),
    ]

    out_buf = io.BytesIO()
    for idx, (clause_txt, role) in enumerate(clauses):
        if role == "settle":
            mm_pitch, mm_rate, _ = "+9Hz", "+17%", 0.08
        elif role == "lift":
            mm_pitch, mm_rate, _ = "+14Hz", "+22%", 0.04
        else:
            mm_pitch, mm_rate, _ = lift_cycle[idx % len(lift_cycle)]

        paced_clause = re.sub(
            r"(?<![A-Za-z])([A-Za-z][A-Za-z0-9\-\.]*)(?![A-Za-z])",
            r" \1 ",
            clause_txt,
        )
        paced_clause = re.sub(r"(?:،\s*){2,}", "၊ ", paced_clause)
        paced_clause = re.sub(r"^\s*،\s*", "", paced_clause)
        paced_clause = re.sub(r"\s*،\s*([။!?])", r"\1", paced_clause)
        paced_clause = re.sub(r"\s+", " ", paced_clause).strip()
        if paced_clause:
            communicate = edge_tts.Communicate(
                text=paced_clause,
                voice="my-MM-NilarNeural",
                rate=mm_rate,
                pitch=mm_pitch,
            )
            async for ev in communicate.stream():
                if ev.get("type") == "audio" and ev.get("data"):
                    out_buf.write(ev["data"])

    audio_data = out_buf.getvalue()
    if not audio_data:
        return False

    with open(out_path, "wb") as f:
        f.write(audio_data)
    return os.path.exists(out_path) and os.path.getsize(out_path) > 0


async def send_voice_reply(update: Update, context: ContextTypes.DEFAULT_TYPE, reply_text: str):
    spoken = _build_conversational_speech(reply_text)
    if not spoken:
        return

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as tmp:
            tmp_path = tmp.name

        saved_ok = False
        for _ in range(2):
            try:
                saved_ok = await asyncio.wait_for(
                    _render_expressive_edge_tts(spoken, tmp_path),
                    timeout=35.0,
                )
                if saved_ok:
                    break
            except Exception:
                await asyncio.sleep(0.4)

        if not saved_ok:
            def _make_gtts():
                tts = gTTS(text=spoken.replace("။", " ").replace("၊", " "), lang="my", slow=False)
                tts.save(tmp_path)

            await asyncio.to_thread(_make_gtts)
            saved_ok = os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 0

        if saved_ok:
            with open(tmp_path, "rb") as audio_f:
                await update.message.reply_voice(voice=audio_f)
    except Exception as e:
        print(f"TTS Voice error: {e}")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def _resolve_pending_clarification(user_id: int, transcript_text: str) -> str | None:
    pending = _PENDING_VOICE_CLARIFICATION.get(user_id)
    if not pending:
        return None

    created_at = float(pending.get("created_at") or 0.0)
    if (time.monotonic() - created_at) > CLARIFICATION_TTL_SEC:
        _PENDING_VOICE_CLARIFICATION.pop(user_id, None)
        return None

    verdict = _classify_confirmation(transcript_text)

    if verdict == "confirm":
        _PENDING_VOICE_CLARIFICATION.pop(user_id, None)
        orig_text = pending.get("original_transcript") or pending.get("suggested_meaning") or ""
        orig_route = pending.get("suggested_route") or {}
        if orig_route.get("intent") == "TASK" and orig_route.get("task_action") in {"ADD", "REMIND", "DONE", "DELETE", "UPDATE"}:
            return handle_task_intent(orig_text, orig_route)
        return orig_text or None

    if verdict == "deny":
        _PENDING_VOICE_CLARIFICATION.pop(user_id, None)
        return "ဟုတ်ကဲ့ရှင်၊ ဆက်ပြောဖို့ ပြန်နားထောင်နေပါတယ် — ဘာလုပ်ချင်တာလဲ (သို့မဟုတ်) ဘာမေးချင်တာလဲ ပြောပြပေးပါရှင်။"

    _PENDING_VOICE_CLARIFICATION.pop(user_id, None)
    return None


def _is_explicit_task_command(transcript_text: str, route: dict) -> bool:
    """တကယ်သေချာတဲ့ task/reminder action command ဟုတ်မဟုတ် စစ်ပြီး ပုံမှန်စကားတွေကို task သီးသန့်ဘက် မဆွဲပစ်စေရန် ကာကွယ်သည်။"""
    if route.get("intent") != "TASK":
        return False
    act = (route.get("task_action") or "").upper()
    if act not in {"ADD", "REMIND", "DONE", "DELETE", "UPDATE"}:
        return False
    low = (transcript_text or "").lower()
    has_action_cue = bool(
        route.get("due_at")
        or any(k in low for k in ["remind", "reminder", "မှတ်ထား", "မှတ်ပေး", "သတိပေး", "ပြီးပြီ", "ဖျက်"])
    )
    return has_action_cue


async def handle_voice_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    if user_id != ADMIN_USER_ID:
        return

    if _is_duplicate_voice_update(user_id, update.message.message_id):
        return

    try:
        voice = update.message.voice or update.message.audio
        if not voice:
            return

        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
        ext, mime_type = _resolve_audio_extension_and_mime(voice, bool(update.message.voice))
        audio_duration = getattr(voice, "duration", None)
        tg_file = await context.bot.get_file(voice.file_id)
        audio_bytes = bytes(await tg_file.download_as_bytearray())

        available_groups = get_available_group_names()
        voice_profile_ctx = _get_voice_profile_summary(user_id)

        analysis = await asyncio.to_thread(
            transcribe_and_analyze_voice,
            audio_bytes,
            mime_type,
            f"voice{ext}",
            voice_profile_ctx,
            "",
            available_groups,
        )

        transcript_text = _normalize_heard_transcript((analysis.get("transcript") or "").strip())
        tone_label = analysis.get("tone") or "သဘာဝကျကျ"
        meaning_hint = _normalize_heard_transcript(analysis.get("interpreted_meaning") or transcript_text)

        resolved_from_pending = _resolve_pending_clarification(user_id, transcript_text) if transcript_text else None
        if resolved_from_pending is not None:
            if resolved_from_pending.startswith("ဟုတ်ကဲ့ရှင်၊ ဆက်ပြောဖို့") or "မှတ်ထားလိုက်ပါပြီ" in resolved_from_pending:
                clean_pending_reply = _deduplicate_reply_text(resolved_from_pending)
                save_chat_message(user_id, "user", f"[Voice | {tone_label}]: {transcript_text}")
                save_chat_message(user_id, "assistant", clean_pending_reply)
                evolve_user_profile(user_id, transcript_text, clean_pending_reply)
                await update.message.reply_text(_deduplicate_reply_text(f"🎙️ \"{transcript_text}\"\n\n{clean_pending_reply}"))
                await send_voice_reply(update, context, clean_pending_reply)
                return
            if resolved_from_pending:
                transcript_text = resolved_from_pending

        has_wakeup = bool(re.search(r"(?:သင်ဇာ|သင်ဇာ့|တင်ဇာ|တင်စာ|တေဇာ|ပင်ဇာ|ပင်စာ|သင်စာ)", transcript_text or ""))
        is_unclear_voice = (
            not transcript_text
            or (
                not has_wakeup
                and (bool(analysis.get("ambiguous")) or _looks_unclear_or_ambiguous_transcript(transcript_text, audio_duration))
                and _classify_confirmation(transcript_text) == "other"
                and not _is_new_command_or_task(transcript_text)
            )
        )
        is_vague_remind = (
            "remind" in transcript_text.lower() or "reminder" in transcript_text.lower()
        ) and len(re.sub(r"(?:remind|reminder|ပေးပါ|ရှင်|နော်)", "", transcript_text, flags=re.IGNORECASE).strip()) <= 2

        if is_unclear_voice or is_vague_remind:
            q_txt = (analysis.get("clarification_question") or "").strip()
            if not q_txt:
                if is_vague_remind:
                    q_txt = "ဘာကို remind ပေးစေချင်တာလဲရှင်၊ ဘာလုပ်ရမယ်ဆိုတာ ပြောပြပေးပါနော်။"
                elif transcript_text:
                    q_txt = f"အသံနည်းနည်း မရှင်းလို့ “{transcript_text}” လို့ ဆိုလိုတာလားရှင်၊ ဟုတ်ရင် ဟုတ်တယ်လို့ ပြောပေးပါနော်၊ မဟုတ်ရင် ထပ်ပြောပြပေးပါရှင်။"
                else:
                    q_txt = "အသံကို နည်းနည်း မရှင်းလိုက်ဘူးရှင်၊ ဘာပြောချင်တာလဲ တစ်ခေါက်လောက် ထပ်ပြောပြပေးပါလားရှင်။"
            _PENDING_VOICE_CLARIFICATION[user_id] = {
                "created_at": time.monotonic(),
                "original_transcript": transcript_text,
                "suggested_meaning": meaning_hint,
                "suggested_route": {"intent": "GENERAL"},
            }
            clean_q = _deduplicate_reply_text(q_txt)
            save_chat_message(user_id, "user", f"[Voice | {tone_label}]: {transcript_text or '[Unclear]'}")
            save_chat_message(user_id, "assistant", clean_q)
            await update.message.reply_text(_deduplicate_reply_text(f"🎙️ \"{transcript_text or '...'}\"\n\n{clean_q}"))
            await send_voice_reply(update, context, clean_q)
            return

        _record_voice_profile(user_id, transcript_text, tone_label, meaning_hint)
        save_chat_message(user_id, "user", f"[Voice | {tone_label}]: {transcript_text}")

        allow_voice_ctx = not _is_new_command_or_task(transcript_text)
        if allow_voice_ctx:
            history_ctx = _select_relevant_voice_history(
                user_id,
                transcript_text,
                meaning_hint=meaning_hint,
                is_unclear=False,
                recent_limit=4,
                search_limit=4,
                max_chars=450,
            )
            if not history_ctx and _has_thinzar_wakeup(transcript_text):
                deep_ctx = await asyncio.to_thread(
                    _search_deep_history_with_ai,
                    user_id,
                    transcript_text,
                    meaning_hint,
                    500,
                )
                if deep_ctx:
                    history_ctx = deep_ctx
            route_recent_ctx = history_ctx[-500:] if history_ctx else ""
        else:
            history_ctx = ""
            route_recent_ctx = ""

        route = smart_route_and_parse(
            transcript_text,
            available_groups,
            recent_ctx=route_recent_ctx,
            user_pref_ctx="",
        )
        intent = route.get("intent", "GENERAL")
        if intent == "GENERAL" and analysis.get("intent_hint") in {"GROUP", "WEB_SEARCH"}:
            intent = analysis["intent_hint"]
            route["intent"] = intent

        if _is_explicit_task_command(transcript_text, route):
            if not (route.get("title") or route.get("task_title")):
                route["title"] = transcript_text
            raw_t_reply = handle_task_intent(transcript_text, route) or ""
            if len(raw_t_reply) > 450 and ("Task စာရင်း" in raw_t_reply or "Pending" in raw_t_reply):
                reply = "လက်ရှိ task စာရင်းကို စာနဲ့ /tasks မှာ အသေးစိတ် ကြည့်နိုင်ပါတယ်ရှင်။"
            else:
                reply = raw_t_reply
        elif intent == "GROUP":
            reply = handle_group_query(transcript_text, route)
        elif intent == "WEB_SEARCH":
            search_q = route.get("search_query") or transcript_text
            eng_q = route.get("english_search_query")
            reply = perform_hybrid_web_search(search_q, english_query=eng_q, history_ctx=history_ctx)
        else:
            cal_ctx = get_myanmar_calendar_context()
            prompt = f"""
အသုံးပြုသူက Voice message ဖြင့် ပြောကြားလာသည်ကို နားထောင်ခွဲခြမ်းစိတ်ဖြာထားခြင်း ဖြစ်သည်။
Current Myanmar Calendar & Time:
{cal_ctx}

Voice Tone & Meaning Profile:
{voice_profile_ctx or "လက်ရှိ အသံလေသံ: " + tone_label}
လက်ရှိ Voice လေသံ: {tone_label}
နားလည်ထားသော စကား: {transcript_text}

Context (ဆက်စပ်မှုရှိမှသာ အသုံးပြုပါ):
{route_recent_ctx or "မသုံးပါ"}

User Voice Transcript: "{transcript_text}"

ညွှန်ကြားချက်များ:
- အခုနောက်ဆုံး ပြောတဲ့ စကား ("{transcript_text}") ကို အဓိက ဦးစားပေး ဖြေပါ၊ ဆက်စပ်မှုရှိမှသာ အရှေ့မှတ်တမ်းကို ယူပါ။ သက်ဆိုင်မှုမရှိသော အကြောင်းအရာဟောင်းများကို ထပ်မပြောပါနှင့်။
- လူတစ်ယောက် သဘာဝကျကျ စကားပြောနေသလို ရှင်းရှင်းလင်းလင်း၊ သွက်သွက်လက်လက်နဲ့ ရှေ့နောက် ချိတ်ဆက်မိအောင် ဖြေဆိုပါ (ဤစာအတိုင်းပင် အသံဖြင့် ပြန်ပြောပြမည်)။
- သင်ဇာ (Thinzar) အမည်ရှိ မြန်မာမိန်းကလေးဟန် AI Assistant အဖြစ် ရင်းရင်းနှီးနှီး၊ သဘာဝကျကျ ဖြေဆိုပါ။
- မြန်မာစာလုံးပေါင်းနှင့် သတ်ပုံများကို မှန်ကန်စွာ ရေးသားပါ။
- 'မောင်' ဟု ဆေးသောက်ရန်နှင့် မိသားစု/ကလေး Task များမှလွဲ၍ မသုံးပါနှင့်။
"""
            reply = call_ai_with_3tier_fallback(prompt)

        normalized_reply = _normalize_mm_spelling_and_voice(reply or "")
        clean_reply = _deduplicate_reply_text(normalized_reply)

        save_chat_message(user_id, "assistant", clean_reply)
        evolve_user_profile(user_id, transcript_text, clean_reply)

        await update.message.reply_text(_deduplicate_reply_text(f"🎙️ \"{transcript_text}\"\n\n{clean_reply}"))
        await send_voice_reply(update, context, clean_reply)

    except Exception as e:
        print(f"Error handling voice message: {e}")
        err_msg = "အသံနဲ့ ပြန်ဖြေရာမှာ ခဏအခက်အခဲ ရှိနေပါတယ်ရှင်၊ နောက်မှ ထပ်စမ်းကြည့်ပါ။"
        await update.message.reply_text(_deduplicate_reply_text(err_msg))












































