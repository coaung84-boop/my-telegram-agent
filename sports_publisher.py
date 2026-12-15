import os
import re
import json
import time
import hashlib
import urllib.parse
from io import BytesIO
from datetime import timedelta

import requests
from PIL import Image, ImageDraw, ImageFont

from sports_data import (
    supabase,
    SPORTS_BOT_TOKEN,
    MAIN_BOT_TOKEN,
    ADMIN_USER_ID,
    LIVESCORE_DOMAIN,
    _now_mm_dt,
    _now_mm_str,
    _normalize_mode,
    _normalize_single_platform,
    _collect_sports_bundle,
    _collect_live_match_snapshot,
    _match_football_data_event,
    _fetch_football_data_match_events,
    _token_words,
)

GEMINI_KEYS: list[str] = []
for _k_env in (
    "SPORTS_GEMINI_API_KEY",
    "SPORTS_GEMINI_API_KEY_2",
    "SPORTS_GEMINI_API_KEY_3",
    "GEMINI_API_KEY",
    "GEMINI_API_KEY_2",
    "GEMINI_API_KEY_3",
):
    _kv = (os.getenv(_k_env) or "").strip()
    if _kv and _kv not in GEMINI_KEYS:
        GEMINI_KEYS.append(_kv)

GEMINI_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.5-pro",
    "gemini-2.0-flash",
]
_SPORTS_GEMINI_COOLDOWN_UNTIL: dict[str, float] = {}


def _clean_sports_output_text(txt: str) -> str:
    s = (txt or "").strip()
    s = re.sub(r"^\s*```(?:markdown|json|text)?\s*\n?", "", s, flags=re.I)
    s = re.sub(r"\n?\s*```\s*$", "", s)
    s = s.replace("**", "")
    s = s.replace("##", "")
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _call_sports_ai(prompt: str, max_tokens: int = 2400) -> str:
    if not GEMINI_KEYS:
        return ""
    now_m = time.monotonic()
    for m_name in GEMINI_MODELS:
        for k_idx, k_val in enumerate(GEMINI_KEYS):
            slot = f"{k_idx}:{m_name}"
            if now_m < _SPORTS_GEMINI_COOLDOWN_UNTIL.get(slot, 0.0):
                continue
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{m_name}:generateContent?key={k_val}"
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.45,
                    "maxOutputTokens": max_tokens,
                },
            }
            try:
                r = requests.post(url, json=payload, timeout=45)
                if r.status_code == 200:
                    data = r.json() if r.text else {}
                    cands = data.get("candidates") or []
                    if cands:
                        parts = ((cands[0].get("content") or {}).get("parts") or [])
                        text_out = "".join([(p.get("text") or "") for p in parts]).strip()
                        if text_out:
                            return _clean_sports_output_text(text_out)
                elif r.status_code in (429, 500, 502, 503, 504):
                    _SPORTS_GEMINI_COOLDOWN_UNTIL[slot] = time.monotonic() + (120.0 if r.status_code == 429 else 35.0)
                    print(f"[sports_worker] Gemini {slot} status {r.status_code}, rotating...", flush=True)
                    continue
                else:
                    print(f"[sports_worker] Gemini {slot} non-retry status {r.status_code}: {(r.text or '')[:180]}", flush=True)
                    _SPORTS_GEMINI_COOLDOWN_UNTIL[slot] = time.monotonic() + 60.0
                    continue
            except Exception as e:
                _SPORTS_GEMINI_COOLDOWN_UNTIL[slot] = time.monotonic() + 20.0
                print(f"[sports_worker] Gemini {slot} error: {e}", flush=True)
                continue
    return ""


def _build_media_package(topic: str, mode: str = "preview", platforms: list | None = None) -> dict:
    mode_norm = _normalize_mode(mode)
    plat = _normalize_single_platform(platforms)
    bundle = _collect_sports_bundle(topic, mode_norm)
    now_str = _now_mm_str()

    if mode_norm == "predictions":
        prompt = f"""
You are a Burmese sports betting & football analyst for a Facebook page.
Current time (Myanmar Time): {now_str}
User Topic / Request: {topic}
Platform: {plat}

Grounded Source Data:
[Odds / Daily Fixtures / Tipsomatic / WhoScored / Preview Data]
{bundle["livescore"][:8500]}

[Additional Sports News / Match Context]
{bundle["extra"][:3000]}

Write a crisp, high-value, well-structured Burmese Facebook post covering ALL relevant fixtures and match odds found in the data for the requested date/topic.
STRICT ACCURACY RULES:
- Use ONLY odds, dates, times, teams, and facts present in the source data above.
- Do NOT invent odds or match results not in the data.
- If a match has 1 / X / 2 odds in the data, present them clearly and explain the statistical/tactical lean concisely in natural Burmese.
- Keep formatting clean with bullet points and readable line breaks (NO ** markdown asterisks, NO ## headers).
- End with a short disclaimer in Burmese that betting/predictions carry risk.
"""
        raw = _call_sports_ai(prompt, max_tokens=2800)
        if not raw:
            raw = (
                f"⚽ {topic}\n\n"
                f"📅 {now_str}\n\n"
                f"{bundle['livescore'][:1800]}\n\n"
                f"⚠️ ခန့်မှန်းချက်များသည် ရရှိထားသော အချက်အလက်များအပေါ် အခြေခံထားပြီး အန္တရာယ်ရှိနိုင်ပါသည်။"
            )
        fb_caption = raw.strip()
        return {
            "fb_caption": fb_caption[:2150],
            "tt_script": "",
            "yt_title": "",
            "yt_description": "",
            "yt_script": "",
            "raw": raw,
        }

    if mode_norm == "results_odds":
        prompt = f"""
You are a Burmese football results & odds recap writer for a Facebook page.
Current time (Myanmar Time): {now_str}
Topic / Scope: {topic}
Platform: {plat}

Grounded Source Data:
[Odds & Window Context]
{bundle["livescore"][:7500]}

[Results, Scorers & Match Reports]
{bundle["extra"][:7500]}

Write a clean, accurate Burmese Facebook recap of finished matches in the requested window, including full-time scores, goalscorers/minutes/red cards where verified, and pre-match 1X2 odds where available.
STRICT ACCURACY RULES:
- Stick strictly to the provided data. Never fabricate goalscorers, minutes, scores, or odds.
- If a scorer or odds detail is missing in the data, do not guess it.
- Use clean Burmese formatting without ** or ##.
"""
        raw = _call_sports_ai(prompt, max_tokens=2800)
        if not raw:
            raw = (
                f"⚽ ပွဲစဉ်ရလဒ်များနှင့် Odds အနှစ်ချုပ်\n\n"
                f"📅 {now_str}\n\n"
                f"{bundle['extra'][:1400]}\n\n"
                f"{bundle['livescore'][:1000]}"
            )
        return {
            "fb_caption": raw.strip()[:2150],
            "tt_script": "",
            "yt_title": "",
            "yt_description": "",
            "yt_script": "",
            "raw": raw,
        }

    mode_instructions = {
        "preview": "Write an engaging Burmese match preview covering form, team news/injuries, head-to-head context, tactical matchup, and key things to watch.",
        "post": "Write a sharp Burmese post-match analysis covering scoreline context, tactical execution, turning points, and standout performers based strictly on the provided sources.",
        "news": "Write a clear Burmese football news update summarizing key squad/injury/club updates and upcoming context from the provided sources.",
        "transfers": "Write a structured Burmese transfer roundup covering confirmed moves, negotiations, fees/contracts, and rumoured targets strictly from the provided sources.",
        "daily": "Write a punchy Burmese daily football digest covering top scores, storylines, and fixtures from the provided sources.",
        "debate": "Write a lively Burmese football debate/comparison post presenting two clear viewpoints, pros/cons, and key facts from the provided sources.",
        "live": "Write a concise, fast-paced Burmese live match update covering current score, key events, and momentum from the provided sources.",
        "breaking": "Write an urgent, factual Burmese breaking football news post based strictly on the provided sources.",
        "banter": "Write a witty, playful Burmese football banter post keeping jokes lighthearted and grounded in real match/club context from the sources.",
    }
    instr = mode_instructions.get(mode_norm, mode_instructions["preview"])

    prompt = f"""
You are a Burmese sports content creator for Facebook.
Current time (Myanmar Time): {now_str}
Topic: {topic}
Mode: {mode_norm}
Instruction: {instr}

Primary Source Data ({LIVESCORE_DOMAIN}):
{bundle["livescore"][:7500]}

Secondary Sports Sources:
{bundle["extra"][:5500]}

STRICT RULES:
- Use ONLY facts present in the source data above. Do not invent scores, lineups, injuries, transfers, or quotes.
- Write naturally in Burmese without ** markdown asterisks or ## headers.
- Keep it well-structured, readable, and engaging for Facebook.
"""
    raw = _call_sports_ai(prompt, max_tokens=2400)
    if not raw:
        raw = f"⚽ {topic} ({mode_norm})\n\n{bundle['livescore'][:1600]}"
    return {
        "fb_caption": raw.strip()[:2150],
        "tt_script": "",
        "yt_title": "",
        "yt_description": "",
        "yt_script": "",
        "raw": raw,
    }


def _normalize_live_match_key(topic: str) -> str:
    raw = (topic or "").strip().lower()
    raw = re.sub(r"\b(live|score|scores|match|update|updates|today|tonight|vs|v)\b", " ", raw)
    words = sorted(_token_words(raw))
    if words:
        return "_".join(words[:6])[:80]
    cleaned = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    return (cleaned or "live_match")[:80]


def _build_live_update_message(
    topic: str,
    snapshot_text: str,
    fd_event_text: str = "",
    update_count: int = 1,
    is_finished: bool = False,
) -> str:
    now_str = _now_mm_str()
    status_label = "🏁 FULL-TIME / FINAL UPDATE" if is_finished else f"🔴 LIVE UPDATE #{update_count}"
    prompt = f"""
You are a Burmese live football score & match tracker bot for Facebook.
Current time (Myanmar Time): {now_str}
Match / Topic: {topic}
Update Status: {status_label}

Structured Feed Data:
{fd_event_text[:3000] if fd_event_text else "None"}

Live Search / Commentary Snapshot:
{snapshot_text[:5500] if snapshot_text else "None"}

Write a crisp, accurate Burmese live update post for Facebook.
STRICT RULES:
- Use ONLY scores, minutes, scorers, cards, and statuses explicitly present in the data above.
- Never guess or invent goals, scorers, or minutes.
- Include the current status ({status_label}) and time ({now_str}).
- Do not use ** or ## formatting.
"""
    out = _call_sports_ai(prompt, max_tokens=1200)
    if out:
        return out.strip()[:2000]
    fallback_body = fd_event_text.strip() or snapshot_text.strip()[:900] or topic
    return f"{status_label}\n🕒 {now_str}\n\n{fallback_body}"[:2000]


def _find_topic_image_url(topic: str) -> str:
    q_low = (topic or "").lower()
    if not q_low:
        return ""
    try:
        r = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "generator": "search",
                "gsrsearch": f"{topic} football",
                "gsrnamespace": 6,
                "gsrlimit": 5,
                "prop": "imageinfo",
                "iiprop": "url|mime",
                "format": "json",
            },
            headers={"User-Agent": "ThinzarSportsBot/1.0"},
            timeout=10,
        )
        if r.status_code == 200:
            pages = ((r.json() or {}).get("query") or {}).get("pages") or {}
            for p in pages.values():
                infos = p.get("imageinfo") or []
                if infos:
                    mime = (infos[0].get("mime") or "").lower()
                    url = (infos[0].get("url") or "").strip()
                    if mime in ("image/jpeg", "image/png", "image/webp") and url.startswith("http"):
                        return url
    except Exception:
        pass
    return ""


def _load_font(size: int, bold: bool = False):
    candidates = []
    if bold:
        candidates.extend([
            "/usr/share/fonts/truetype/noto/NotoSansMyanmar-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ])
    candidates.extend([
        "/usr/share/fonts/truetype/noto/NotoSansMyanmar-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ])
    for fp in candidates:
        if os.path.exists(fp):
            try:
                return ImageFont.truetype(fp, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _build_branded_graphic_bytes(headline: str, subline: str = "", badge: str = "SPORTS UPDATE") -> bytes:
    w, h = 1200, 630
    img = Image.new("RGB", (w, h), (15, 23, 42))
    draw = ImageDraw.Draw(img)

    for y in range(h):
        ratio = y / max(1, h - 1)
        r_col = int(15 + (30 - 15) * ratio)
        g_col = int(23 + (41 - 23) * ratio)
        b_col = int(42 + (82 - 42) * ratio)
        draw.line([(0, y), (w, y)], fill=(r_col, g_col, b_col))

    draw.rectangle([0, 0, w, 12], fill=(34, 197, 94))
    draw.rectangle([60, 56, 320, 102], fill=(34, 197, 94))
    font_badge = _load_font(22, bold=True)
    draw.text((78, 66), (badge or "SPORTS UPDATE")[:28].upper(), fill=(15, 23, 42), font=font_badge)

    font_title = _load_font(44, bold=True)
    font_sub = _load_font(26, bold=False)
    font_foot = _load_font(20, bold=False)

    title_clean = re.sub(r"\s+", " ", (headline or "Football Update")).strip()[:140]
    words = title_clean.split(" ")
    lines = []
    cur = ""
    for word in words:
        cand = f"{cur} {word}".strip()
        if len(cand) <= 34:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = word
            if len(lines) >= 4:
                break
    if cur and len(lines) < 4:
        lines.append(cur)

    y_cursor = 155
    for ln in lines:
        draw.text((64, y_cursor), ln, fill=(248, 250, 252), font=font_title)
        y_cursor += 62

    if subline:
        sub_clean = re.sub(r"\s+", " ", subline).strip()[:120]
        draw.text((64, min(y_cursor + 18, 450)), sub_clean, fill=(148, 163, 184), font=font_sub)

    draw.line([(64, 545), (w - 64, 545)], fill=(51, 65, 85), width=2)
    draw.text((64, 562), f"သင်ဇာ Sports Desk • {_now_mm_str()}", fill=(148, 163, 184), font=font_foot)

    buf = BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _prepare_post_photo_bytes(topic: str, caption: str, mode: str = "preview") -> bytes:
    img_url = _find_topic_image_url(topic)
    if img_url:
        try:
            r = requests.get(img_url, headers={"User-Agent": "ThinzarSportsBot/1.0"}, timeout=10)
            if r.status_code == 200 and r.content:
                im = Image.open(BytesIO(r.content)).convert("RGB")
                im = im.resize((1200, 630))
                out = BytesIO()
                im.save(out, format="JPEG", quality=86)
                return out.getvalue()
        except Exception:
            pass
    first_line = next((ln.strip() for ln in (caption or "").splitlines() if ln.strip()), topic)
    return _build_branded_graphic_bytes(
        headline=first_line,
        subline=topic,
        badge=f"SPORTS • {_normalize_mode(mode).upper()}",
    )


def _publish_facebook_feed(page_id: str, page_token: str, message: str, photo_bytes: bytes | None = None) -> tuple[bool, str]:
    pid = (page_id or "").strip()
    ptok = (page_token or "").strip()
    if not pid or not ptok:
        return False, "Missing FB_PAGE_ID or FB_PAGE_ACCESS_TOKEN"
    try:
        if photo_bytes:
            url = f"https://graph.facebook.com/v21.0/{urllib.parse.quote(pid)}/photos"
            r = requests.post(
                url,
                data={"caption": (message or "")[:2150], "access_token": ptok},
                files={"source": ("sports.jpg", photo_bytes, "image/jpeg")},
                timeout=30,
            )
        else:
            url = f"https://graph.facebook.com/v21.0/{urllib.parse.quote(pid)}/feed"
            r = requests.post(
                url,
                data={"message": (message or "")[:2150], "access_token": ptok},
                timeout=25,
            )
        data = r.json() if r.text else {}
        if r.status_code in (200, 201) and (data.get("id") or data.get("post_id")):
            return True, str(data.get("post_id") or data.get("id"))
        err_msg = ((data.get("error") or {}).get("message")) or f"HTTP {r.status_code}: {(r.text or '')[:200]}"
        return False, err_msg
    except Exception as e:
        return False, str(e)


def _publish_or_update_facebook_live(
    page_id: str,
    page_token: str,
    existing_post_id: str | None,
    message: str,
) -> tuple[bool, str, bool]:
    pid = (page_id or "").strip()
    ptok = (page_token or "").strip()
    if not pid or not ptok:
        return False, existing_post_id or "", False
    msg_clean = (message or "").strip()[:2000]
    if existing_post_id:
        try:
            edit_url = f"https://graph.facebook.com/v21.0/{urllib.parse.quote(str(existing_post_id).strip())}"
            r = requests.post(edit_url, data={"message": msg_clean, "access_token": ptok}, timeout=20)
            data = r.json() if r.text else {}
            if r.status_code == 200 and data.get("success") is not False and not data.get("error"):
                return True, str(existing_post_id), True
        except Exception:
            pass
    ok, post_ref = _publish_facebook_feed(pid, ptok, msg_clean, photo_bytes=None)
    return ok, post_ref, False


def _send_telegram_text(chat_id: int | str, text: str, bot_token: str | None = None):
    tok = (bot_token or SPORTS_BOT_TOKEN or MAIN_BOT_TOKEN or "").strip()
    if not tok or not chat_id or not text:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{tok}/sendMessage",
            json={"chat_id": chat_id, "text": text[:4000]},
            timeout=15,
        )
    except Exception as e:
        print(f"[sports_worker] Telegram send error: {e}", flush=True)


def _send_telegram_with_markup(chat_id: int | str, text: str, reply_markup: dict, bot_token: str | None = None):
    tok = (bot_token or SPORTS_BOT_TOKEN or MAIN_BOT_TOKEN or "").strip()
    if not tok or not chat_id or not text:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{tok}/sendMessage",
            json={"chat_id": chat_id, "text": text[:4000], "reply_markup": reply_markup},
            timeout=15,
        )
    except Exception as e:
        print(f"[sports_worker] Telegram markup send error: {e}", flush=True)


def _send_telegram_photo_with_markup(
    chat_id: int | str,
    photo_bytes: bytes,
    caption: str,
    reply_markup: dict,
    bot_token: str | None = None,
) -> bool:
    tok = (bot_token or SPORTS_BOT_TOKEN or MAIN_BOT_TOKEN or "").strip()
    if not tok or not chat_id or not photo_bytes:
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{tok}/sendPhoto",
            data={
                "chat_id": str(chat_id),
                "caption": (caption or "")[:1000],
                "reply_markup": json.dumps(reply_markup),
            },
            files={"photo": ("sports.jpg", photo_bytes, "image/jpeg")},
            timeout=25,
        )
        return r.status_code in (200, 201)
    except Exception as e:
        print(f"[sports_worker] Telegram photo send error: {e}", flush=True)
        return False
