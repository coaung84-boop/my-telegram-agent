import os
import re
import io
import json
import time
import base64
from pathlib import Path
from datetime import timedelta

import requests
from PIL import Image, ImageDraw, ImageEnhance, ImageFont

from sports_data import (
    MYANMAR_WEEKDAYS,
    GEMINI_KEYS,
    GEMINI_MODELS,
    TAVILY_API_KEYS,
    tavily_search_with_fallback,
    _fetch_newsdata_io_articles,
    _get_last_news_image_url,
    _now_mm_dt,
    _normalize_mode,
)


def _now_mm_str() -> str:
    now_mm = _now_mm_dt()
    return now_mm.strftime(f"%Y-%m-%d ({MYANMAR_WEEKDAYS[now_mm.weekday()]}) %H:%M MMT (+06:30)")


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

    if merged_msg and "#Thebroadcaster" not in merged_msg:
        merged_msg = f"{merged_msg}\n\n#Thebroadcaster #တိုက်ရိုက်ရလဒ် #ဘောလုံး".strip()

    if not sig:
        sig = re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9:\- ]+", " ", block_txt[:220])).strip()

    return merged_msg, sig, is_finished

_MYANMAR_FONT_CACHE_PATH = "/tmp/NotoSansMyanmar-Regular.ttf"
_MYANMAR_FONT_URLS = [
    "https://github.com/google/fonts/raw/main/ofl/notosansmyanmar/NotoSansMyanmar%5Bwdth%2Cwght%5D.ttf",
    "https://github.com/notofonts/myanmar/raw/main/fonts/NotoSansMyanmar/unhinted/ttf/NotoSansMyanmar-Regular.ttf",
]


def _ensure_myanmar_font_file() -> str:
    local_paths = [
        "/usr/share/fonts/truetype/noto/NotoSansMyanmar-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansMyanmar-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansMyanmarUI-Regular.ttf",
        "fonts/NotoSansMyanmar-Regular.ttf",
        "NotoSansMyanmar-Regular.ttf",
        _MYANMAR_FONT_CACHE_PATH,
    ]
    for p in local_paths:
        if p and os.path.exists(p) and os.path.getsize(p) > 20000:
            return p
    for u in _MYANMAR_FONT_URLS:
        try:
            r = requests.get(u, timeout=8)
            if r.status_code == 200 and r.content and len(r.content) > 20000:
                with open(_MYANMAR_FONT_CACHE_PATH, "wb") as f:
                    f.write(r.content)
                return _MYANMAR_FONT_CACHE_PATH
        except Exception:
            continue
    return ""


def _load_graphic_font(size: int = 24, bold: bool = False):
    font_candidates = [
        "/usr/share/fonts/truetype/noto/NotoSansMyanmar-Bold.ttf" if bold else "/usr/share/fonts/truetype/noto/NotoSansMyanmar-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansMyanmar-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansMyanmarUI-Bold.ttf" if bold else "/usr/share/fonts/truetype/noto/NotoSansMyanmarUI-Regular.ttf",
        "fonts/NotoSansMyanmar-Regular.ttf",
        _MYANMAR_FONT_CACHE_PATH,
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for fp in font_candidates:
        if fp and os.path.exists(fp):
            try:
                f_obj = ImageFont.truetype(fp, size=size)
                setattr(f_obj, "_resolved_path", fp)
                return f_obj
            except Exception:
                continue

    ensured = _ensure_myanmar_font_file()
    if ensured:
        try:
            f_obj = ImageFont.truetype(ensured, size=size)
            setattr(f_obj, "_resolved_path", ensured)
            return f_obj
        except Exception:
            pass

    d_font = ImageFont.load_default()
    setattr(d_font, "_resolved_path", None)
    return d_font


def _supports_myanmar_font(font_obj) -> bool:
    fp = getattr(font_obj, "_resolved_path", None) or getattr(font_obj, "path", None) or ""
    low = str(fp).lower()
    return bool(low and ("myanmar" in low or "noto" in low))


def _score_image_url_relevance(url: str, context_text: str, kw_tokens: list[str]) -> int:
    low_u = (url or "").lower()
    low_c = (context_text or "").lower()
    score = 0
    for kw in kw_tokens:
        if kw in low_u:
            score += 7
        if kw in low_c:
            score += 3
    if any(dom in low_u for dom in ("bbc", "skysports", "guardian", "espn", "premierleague", "getty", "reuters", "apimages", "alamy", "onefootball", "goal")):
        score += 5
    if any(bad in low_u for bad in ("thumbnail", "thumb_", "_sm", "_xs", "small", "tiny", "sprite", "icon", "logo")):
        score -= 8
    return score


def _extract_ranked_image_urls(
    res_obj: dict | None,
    bad_tokens: tuple[str, ...],
    kw_tokens: list[str],
) -> list[str]:
    if not isinstance(res_obj, dict):
        return []
    ctx_parts: list[str] = []
    for r_item in (res_obj.get("results") or []):
        if isinstance(r_item, dict):
            ctx_parts.append(f"{r_item.get('title') or ''} {r_item.get('content') or ''} {r_item.get('url') or ''}")
    ctx_blob = " ".join(ctx_parts)

    scored: list[tuple[int, str]] = []
    seen = set()
    for im in (res_obj.get("images") or []):
        u = im.get("url") if isinstance(im, dict) else str(im or "")
        u = (u or "").strip()
        if not u.startswith("http"):
            continue
        low = u.lower()
        if any(bad in low for bad in bad_tokens):
            continue
        if u in seen:
            continue
        seen.add(u)
        sc = _score_image_url_relevance(u, ctx_blob, kw_tokens)
        scored.append((sc, u))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [u for _, u in scored]


def _find_topic_image_urls(topic: str, mode: str) -> tuple[str, str]:
    if not TAVILY_API_KEYS:
        return "", ""
    main_url = ""
    bad_tokens = ("logo", "icon", "avatar", "sprite", "svg", "placeholder", "banner", "ad_")
    clean_t = re.sub(
        r"\b(?:today|tomorrow|predictions?|prediction|preview|post|results?|odds|live|breaking|news|fb|facebook|\d{4}-\d{2}-\d{2})\b",
        " ",
        topic or "",
        flags=re.I,
    )
    clean_t = re.sub(r"\s+", " ", clean_t).strip() or (topic or "football")
    kw_tokens = [w.lower() for w in re.findall(r"[A-Za-z0-9]{3,}", clean_t) if w.lower() not in ("the", "and", "for", "with")]

    try:
        q_m = f"{clean_t} football match stadium player"
        res = tavily_search_with_fallback(
            query=q_m,
            topic="news" if mode in ("breaking", "news", "transfers", "banter", "post") else "general",
            search_depth="basic",
            max_results=8,
            include_images=True,
        )
        ranked = _extract_ranked_image_urls(res, bad_tokens, kw_tokens)
        if ranked:
            main_url = ranked[0]
    except Exception as e:
        print(f"[sports_worker] Image search warning: {e}", flush=True)
    return main_url, ""

def _mode_accent_palette(mode: str) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    m = _normalize_mode(mode)
    palettes = {
        "predictions": ((245, 158, 11), (14, 116, 144)),
        "post": ((16, 185, 129), (30, 41, 59)),
        "breaking": ((239, 68, 68), (127, 29, 29)),
        "transfers": ((56, 189, 248), (30, 64, 175)),
        "banter": ((251, 146, 60), (88, 28, 135)),
        "results_odds": ((34, 197, 94), (15, 23, 42)),
    }
    return palettes.get(m, ((56, 189, 248), (2, 132, 199)))


def _build_branded_graphic_bytes(topic: str, mode: str) -> bytes:
    w, h = 1200, 630
    accent, accent_dark = _mode_accent_palette(mode)
    base_rgba = Image.new("RGBA", (w, h), (9, 14, 26, 255))
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # Diagonal broadcast energy panels
    draw.polygon([(w - 460, 0), (w, 0), (w, h), (w - 180, h)], fill=(*accent_dark, 110))
    draw.polygon([(w - 485, 0), (w - 455, 0), (w - 175, h), (w - 205, h)], fill=(*accent, 190))

    # Subtle pitch center-circle motif on the right
    cx, cy = w - 210, h // 2
    draw.ellipse([cx - 150, cy - 150, cx + 150, cy + 150], outline=(*accent, 65), width=3)
    draw.line([(cx - 210, cy), (cx + 210, cy)], fill=(*accent, 55), width=2)

    f_pill = _load_graphic_font(22, bold=True)
    f_title = _load_graphic_font(48, bold=True)
    f_sub = _load_graphic_font(24, bold=False)

    mode_lbl = _normalize_mode(mode).replace("_", " ").upper()
    pill_txt = f"THE BROADCASTER  •  {mode_lbl}"
    pw, ph = _measure_text_box(draw, pill_txt, f_pill)
    draw.rounded_rectangle([64, 64, 64 + pw + 36, 64 + ph + 18], radius=10, fill=(*accent, 225))
    draw.text((82, 73), pill_txt, font=f_pill, fill=(10, 15, 28, 255))

    clean_topic = re.sub(r"\s+", " ", (topic or "Football Update").strip())[:95]
    words = clean_topic.split()
    lines: list[str] = []
    cur = ""
    for word in words:
        cand = f"{cur} {word}".strip()
        tw, _ = _measure_text_box(draw, cand, f_title)
        if tw <= 760:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)

    y_cursor = 175
    for ln in lines[:3]:
        draw.text((66, y_cursor + 3), ln, font=f_title, fill=(0, 0, 0, 160))
        draw.text((64, y_cursor), ln, font=f_title, fill=(248, 250, 252, 255))
        y_cursor += 72

    draw.rounded_rectangle([64, h - 116, 196, h - 108], radius=4, fill=(*accent, 240))
    desk_txt = "MMT Sports Desk"
    dw, _ = _measure_text_box(draw, desk_txt, f_sub)
    draw.rounded_rectangle([56, h - 98, 286, h - 54], radius=8, fill=(15, 23, 42, 220))
    draw.text((70, h - 90), "#Thebroadcaster", font=f_sub, fill=(248, 250, 252, 250))
    draw.rounded_rectangle([w - dw - 96, h - 98, w - 56, h - 54], radius=8, fill=(15, 23, 42, 235))
    draw.text((w - dw - 76, h - 90), desk_txt, font=f_sub, fill=(254, 240, 138, 250))

    final_img = Image.alpha_composite(base_rgba, overlay).convert("RGB")
    buf = io.BytesIO()
    final_img.save(buf, format="JPEG", quality=90, optimize=True)
    return buf.getvalue()

def _parse_results_rows_for_card(text: str, max_rows: int = 4) -> list[dict]:
    rows: list[dict] = []
    cur: dict | None = None
    for raw_ln in (text or "").splitlines():
        ln = re.sub(r"[*_`]+", "", raw_ln or "").strip()
        ln = re.sub(r"\s*\((?:FT|AET|PEN(?:\s+\d+-\d+)?)\)\s*$", "", ln, flags=re.I).strip()
        if not ln:
            continue
        m_match = re.match(r"^[•\-]\s*(.+?)\s+(\d{1,2}\s*[-–:]\s*\d{1,2})\s+(.+)$", ln)
        if m_match:
            if cur:
                rows.append(cur)
            cur = {
                "home": m_match.group(1).strip(),
                "score": re.sub(r"\s*", "", m_match.group(2).replace("–", "-").replace(":", "-")),
                "away": m_match.group(3).strip(),
                "odds": "",
            }
            if len(rows) >= max_rows:
                cur = None
                break
            continue
        if cur and ("ပေါက်ဈေး" in ln or re.search(r"\b\d+\.\d{2}\s*/\s*\d+\.\d{2}\s*/\s*\d+\.\d{2}\b", ln)):
            m_odds = re.search(r"(\d+\.\d{2}\s*/\s*\d+\.\d{2}\s*/\s*\d+\.\d{2})", ln)
            if m_odds:
                cur["odds"] = re.sub(r"\s+", "", m_odds.group(1))
    if cur and len(rows) < max_rows:
        rows.append(cur)
    return rows[:max_rows]


def _build_results_card_bytes(topic: str, results_text: str, date_label: str = "") -> bytes:
    w, h = 1280, 720
    bg_path = _resolve_results_bg_path()

    if bg_path:
        base = Image.open(bg_path).convert("RGBA").resize((w, h), Image.Resampling.LANCZOS)
    else:
        base = Image.new("RGBA", (w, h), (9, 20, 26, 255))
        gdraw = ImageDraw.Draw(base)
        gdraw.polygon([(0, 0), (340, 0), (140, h), (0, h)], fill=(16, 110, 72, 180))
        gdraw.polygon([(w - 300, 0), (w, 0), (w, h), (w - 120, h)], fill=(16, 110, 72, 180))
        gdraw.ellipse([w // 2 - 170, h // 2 - 170, w // 2 + 170, h // 2 + 170], outline=(212, 175, 55, 70), width=3)

    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    f_hdr = _load_graphic_font(22, bold=True)
    f_title = _load_graphic_font(40, bold=True)
    f_sub = _load_graphic_font(20, bold=False)
    f_team = _load_graphic_font(28, bold=True)
    f_score = _load_graphic_font(30, bold=True)
    f_odds = _load_graphic_font(18, bold=False)

    draw.rounded_rectangle([460, 24, 820, 68], radius=8, fill=(212, 175, 55, 245))
    hdr_txt = "THE BROADCASTER"
    hw, hh = _measure_text_box(draw, hdr_txt, f_hdr)
    draw.text(((w - hw) // 2, 24 + (44 - hh) // 2 - 2), hdr_txt, font=f_hdr, fill=(15, 23, 42, 255))

    draw.polygon([(270, 76), (1010, 76), (985, 142), (295, 142)], fill=(13, 115, 78, 245))
    draw.line([(270, 76), (1010, 76)], fill=(234, 197, 84, 255), width=3)
    draw.line([(295, 142), (985, 142)], fill=(234, 197, 84, 255), width=3)
    title_txt = "FULL TIME RESULTS"
    tw, th = _measure_text_box(draw, title_txt, f_title)
    draw.text(((w - tw) // 2, 76 + (66 - th) // 2 - 3), title_txt, font=f_title, fill=(250, 224, 130, 255))

    raw_sub = date_label or re.sub(r"[^\x20-\x7E]+", " ", topic or "")
    sub_txt = _truncate_to_width(draw, raw_sub, f_sub, 860)
    if sub_txt:
        sw, _ = _measure_text_box(draw, sub_txt, f_sub)
        draw.text(((w - sw) // 2, 152), sub_txt, font=f_sub, fill=(226, 232, 240, 225))

    rows = _parse_results_rows_for_card(results_text, max_rows=4)
    start_y = 196
    row_h = 104
    gap = 16
    team_max_w = 275

    for idx in range(4):
        y0 = start_y + idx * (row_h + gap)
        y1 = y0 + row_h
        draw.rounded_rectangle([140, y0, w - 140, y1], radius=14, fill=(12, 24, 34, 210), outline=(212, 175, 55, 165), width=2)

        for sx in (164, w - 232):
            draw.rounded_rectangle([sx, y0 + 18, sx + 68, y1 - 18], radius=10, fill=(25, 42, 58, 235), outline=(148, 163, 184, 160), width=2)

        draw.polygon([(555, y0 + 14), (725, y0 + 14), (708, y1 - 14), (572, y1 - 14)], fill=(15, 23, 42, 245))

        if idx < len(rows):
            r_item = rows[idx]
            home_lbl = _truncate_to_width(draw, r_item["home"], f_team, team_max_w)
            away_lbl = _truncate_to_width(draw, r_item["away"], f_team, team_max_w)
            score_lbl = r_item["score"].replace("-", " : ")
            draw.text((252, y0 + 28), home_lbl, font=f_team, fill=(248, 250, 252, 255))
            sw_s, sh_s = _measure_text_box(draw, score_lbl, f_score)
            draw.text(((w - sw_s) // 2, y0 + (row_h - sh_s) // 2 - 8), score_lbl, font=f_score, fill=(250, 224, 130, 255))
            aw_t, _ = _measure_text_box(draw, away_lbl, f_team)
            draw.text((w - 252 - aw_t, y0 + 28), away_lbl, font=f_team, fill=(248, 250, 252, 255))
            if r_item["odds"]:
                ow, _ = _measure_text_box(draw, r_item["odds"], f_odds)
                draw.text(((w - ow) // 2, y1 - 28), r_item["odds"], font=f_odds, fill=(134, 239, 172, 235))
        else:
            empty_lbl = "-- : --"
            ew, eh = _measure_text_box(draw, empty_lbl, f_score)
            draw.text(((w - ew) // 2, y0 + (row_h - eh) // 2 - 2), empty_lbl, font=f_score, fill=(148, 163, 184, 200))

    final_img = Image.alpha_composite(base, overlay).convert("RGB")
    buf = io.BytesIO()
    final_img.save(buf, format="JPEG", quality=92, optimize=True)
    return buf.getvalue()

def _truncate_to_width(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> str:
    txt = re.sub(r"\s+", " ", (text or "").strip())
    if not txt:
        return ""
    w, _ = _measure_text_box(draw, txt, font)
    if w <= max_w:
        return txt
    while len(txt) > 1:
        txt = txt[:-1].rstrip()
        cand = f"{txt}..."
        w, _ = _measure_text_box(draw, cand, font)
        if w <= max_w:
            return cand
    return "..."


def _resolve_results_bg_path() -> str | None:
    env_path = (os.getenv("RESULTS_CARD_BG_PATH") or "").strip()
    candidates = [
        env_path,
        str(Path(__file__).resolve().parent / "assets" / "results_card_bg.png"),
        "assets/results_card_bg.png",
    ]
    for p in candidates:
        if p and os.path.exists(p):
            return p
    return None

def _download_pil_rgb(url: str, min_w: int = 200, min_h: int = 150) -> Image.Image | None:
    if not url or not url.startswith("http"):
        return None
    try:
        r = requests.get(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            },
            timeout=10,
        )
        if r.status_code == 200 and r.content and len(r.content) <= 8_000_000:
            opened = Image.open(io.BytesIO(r.content))
            if opened.width >= min_w and opened.height >= min_h:
                return opened.convert("RGB")
    except Exception as e:
        print(f"[sports_worker] Image download warning ({url[:60]}): {e}", flush=True)
    return None

def _paste_circular_inset(canvas_rgba: Image.Image, inset_rgb: Image.Image | None, diameter: int = 176):
    if inset_rgb is None:
        return
    try:
        w, h = canvas_rgba.size
        margin = 28
        x0 = w - diameter - margin
        y0 = margin
        ratio = inset_rgb.width / max(1, inset_rgb.height)
        if ratio > 1.0:
            nh = diameter
            nw = int(diameter * ratio)
        else:
            nw = diameter
            nh = int(diameter / ratio)
        resized = inset_rgb.resize((nw, nh), Image.Resampling.LANCZOS)
        lx = max(0, (nw - diameter) // 2)
        ty = max(0, (nh - diameter) // 2)
        sq = resized.crop((lx, ty, lx + diameter, ty + diameter)).convert("RGBA")

        mask = Image.new("L", (diameter, diameter), 0)
        mdraw = ImageDraw.Draw(mask)
        mdraw.ellipse([0, 0, diameter - 1, diameter - 1], fill=255)
        sq.putalpha(mask)

        ring_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        rdraw = ImageDraw.Draw(ring_layer)
        rdraw.ellipse([x0 - 5, y0 - 5, x0 + diameter + 5, y0 + diameter + 5], fill=(245, 197, 66, 245))
        canvas_rgba.alpha_composite(ring_layer)
        canvas_rgba.alpha_composite(sq, (x0, y0))
    except Exception as e:
        print(f"[sports_worker] Circular inset warning: {e}", flush=True)


def _pick_dynamic_spotlight(topic: str, context_blob: str = "") -> dict:
    topic_blob = topic or ""
    ctx_blob = context_blob or ""
    bad_names = {
        "mls1", "liga1", "serie b", "ligue 2", "premier league",
        "la liga", "bundesliga", "serie a", "champions league",
    }

    def _scan_blob(src: str):
        found = []
        for m in re.finditer(
            r"(?:^|[\n•\-📌🔹]\s*)([A-Za-z][A-Za-z0-9 .'\-&]{1,26}?)\s+(?:vs\.?|v\.?|နှင့်)\s+([A-Za-z][A-Za-z0-9 .'\-&]{1,26}?)(?:[^\n\d]{0,50}(\d+\.\d{2})\s*[/=,\s]+\s*(\d+\.\d{2})\s*[/=,\s]+\s*(\d+\.\d{2}))?",
            src,
            flags=re.I | re.M,
        ):
            h_t = re.sub(r"^(?:MMT[:\-\s]*\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2})?\s*)", "", m.group(1).strip(), flags=re.I)
            a_t = re.sub(r"\s*\(.*?\)\s*$", "", m.group(2).strip())
            if not h_t or not a_t or h_t.lower() == a_t.lower():
                continue
            if h_t.lower() in bad_names or a_t.lower() in bad_names:
                continue
            if len(h_t) <= 3 or len(a_t) <= 3:
                continue
            o1 = float(m.group(3)) if m.group(3) else None
            ox = float(m.group(4)) if m.group(4) else None
            o2 = float(m.group(5)) if m.group(5) else None
            spread = abs(o1 - o2) if (o1 is not None and o2 is not None) else 0.0
            found.append((spread, h_t, a_t, o1, ox, o2))
        return found

    matches = _scan_blob(topic_blob) or _scan_blob(ctx_blob)
    if matches:
        matches.sort(key=lambda x: x[0], reverse=True)
        _, h_t, a_t, o1, ox, o2 = matches[0]
        return {"home": h_t, "away": a_t, "o1": o1, "ox": ox, "o2": o2}
    cleaned_topic = re.sub(
        r"\b(?:today|tomorrow|predictions?|prediction|preview|post|results?|odds|live|breaking|news|fb|facebook|tt|yt|\d{4}-\d{2}-\d{2})\b",
        " ",
        topic or "",
        flags=re.I,
    )
    cleaned_topic = re.sub(r"[|]+", " ", cleaned_topic)
    cleaned_topic = re.sub(r"\s+", " ", cleaned_topic).strip()
    parts = re.split(r"\bvs?\.?\b", cleaned_topic, maxsplit=1, flags=re.I)
    home_t = parts[0].strip() if parts else cleaned_topic
    away_t = parts[1].strip() if len(parts) > 1 else ""
    # Avoid truncating league names into broken "England vs Pr"
    if away_t and len(away_t) <= 3:
        away_t = ""
    return {
        "home": home_t or "Football",
        "away": away_t,
        "o1": None,
        "ox": None,
        "o2": None,
    }


def _generate_engaging_short_hook(topic: str, mode: str, context_blob: str = "") -> str:
    mode_norm = _normalize_mode(mode)
    spot = _pick_dynamic_spotlight(topic, context_blob)
    h_t, a_t = spot["home"], spot["away"]
    o1, ox, o2 = spot["o1"], spot["ox"], spot["o2"]

    if mode_norm == "predictions":
        if o1 is not None and o2 is not None:
            if o1 + 0.85 < o2:
                return f"{h_t} ဈေးပြတ်နေပေမဲ့ ထောင်ချောက်ရှိမလား"
            if o2 + 0.85 < o1:
                return f"အဝေးကွင်းမှာ {a_t} အမှန်တကယ် ဖြိုနိုင်မလား"
            if ox is not None and ox <= 3.25:
                return f"{h_t} နဲ့ {a_t} သရေကျဖို့ တင်းနေပြီလား"
        if h_t and a_t:
            return f"{h_t} နဲ့ {a_t} ဘယ်ဘက် ဇာတ်လမ်းပြောင်းမလဲ"
        if h_t and h_t.lower() not in ("football", "england", "premier league"):
            return f"{h_t} ရဲ့ ရုန်းအားကို ကြည့်ရမလား"
        return "ဒီညပွဲစဉ်တွေထဲ ဘယ်အသင်း မှားစရာရှိလဲ"

    fallback_hooks = {
        "preview": f"{h_t} ရဲ့ အားနည်းချက်ကို ဘယ်နေရာမှာ ဖမ်းမလဲ",
        "post": f"ပွဲအပြီးမှာ {h_t} အတွက် အငြင်းပွားစရာ ဖြစ်သွားပြီ",
        "banter": f"{h_t} ပရိသတ်တွေ ဒီည စကားပြောရခက်မလား",
        "breaking": f"{h_t} သတင်းက နောက်ဆက်တွဲ ဘာခေါ်လာမလဲ",
        "transfers": f"{h_t} ရဲ့ အပြောင်းအရွှေ့ မှန်ပါ့မလား",
    }
    return fallback_hooks.get(mode_norm, "ဒီပွဲမှာ ဘယ်သူနိုင်မလဲ")

def _measure_text_box(draw: ImageDraw.ImageDraw, text: str, font_obj) -> tuple[int, int]:
    try:
        bbox = draw.textbbox((0, 0), text, font=font_obj)
        return max(1, bbox[2] - bbox[0]), max(1, bbox[3] - bbox[1])
    except Exception:
        return max(1, len(text) * 18), 36


def _prepare_post_photo_bytes(topic: str, mode: str, hook_line: str = "") -> bytes:
    mode_norm = _normalize_mode(mode)
    accent, accent_dark = _mode_accent_palette(mode_norm)
    use_tavily_img = os.getenv("SPORTS_PHOTO_USE_TAVILY", "0").strip().lower() in ("1", "true", "yes")
    main_url = _find_topic_image_urls(topic, mode_norm)[0] if use_tavily_img else ""
    src_img = _download_pil_rgb(main_url, min_w=240, min_h=150)

    spot = _pick_dynamic_spotlight(topic, hook_line)
    spot_tokens = [
        t.lower()
        for t in re.findall(r"[A-Za-z0-9]{3,}", f"{spot.get('home') or ''} {spot.get('away') or ''} {topic or ''}")
        if t.lower() not in ("the", "and", "for", "with", "today", "tomorrow", "predictions", "prediction", "football", "league", "cup")
    ]
    if src_img is None:
        for nd in _fetch_newsdata_io_articles(f"{spot.get('home') or topic} football", max_results=6):
            cand_u = (nd.get("image_url") or "").strip()
            blob_low = f"{nd.get('title') or ''} {cand_u}".lower()
            if cand_u and cand_u != main_url and (not spot_tokens or any(tok in blob_low for tok in spot_tokens)):
                src_img = _download_pil_rgb(cand_u, min_w=240, min_h=150)
                if src_img is not None:
                    break

    if src_img is None and mode_norm != "predictions":
        cached_img_u = _get_last_news_image_url()
        if cached_img_u and cached_img_u != main_url:
            src_img = _download_pil_rgb(cached_img_u, min_w=240, min_h=150)

    if src_img is None:
        return _build_branded_graphic_bytes(topic, mode_norm)

    target_w, target_h = 1200, 630
    src_ratio = src_img.width / max(1, src_img.height)
    dst_ratio = target_w / target_h
    if src_ratio > dst_ratio:
        new_h, new_w = target_h, int(target_h * src_ratio)
    else:
        new_w, new_h = target_w, int(target_w / src_ratio)

    resized = src_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    cropped = resized.crop((max(0, (new_w - target_w) // 2), max(0, (new_h - target_h) // 2), max(0, (new_w - target_w) // 2) + target_w, max(0, (new_h - target_h) // 2) + target_h))
    cropped = ImageEnhance.Contrast(cropped).enhance(1.12)
    base_rgba = cropped.convert("RGBA")

    overlay = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    band_h = 235
    for y in range(target_h - band_h, target_h):
        alpha = int(((y - (target_h - band_h)) / float(band_h)) * 210)
        odraw.line([(0, y), (target_w, y)], fill=(7, 11, 18, alpha))
    odraw.polygon([(0, target_h - 14), (target_w, target_h - 14), (target_w, target_h), (0, target_h)], fill=(*accent, 235))

    f_badge = _load_graphic_font(20, bold=True)
    f_hook = _load_graphic_font(32, bold=True)
    badge_txt = f"#Thebroadcaster  •  {mode_norm.replace('_', ' ').upper()}"
    bw, bh = _measure_text_box(odraw, badge_txt, f_badge)
    badge_y0 = target_h - band_h + 12
    odraw.rounded_rectangle([32, badge_y0, 56 + bw, badge_y0 + bh + 14], radius=8, fill=(*accent, 235))
    odraw.text((44, badge_y0 + 6), badge_txt, font=f_badge, fill=(10, 15, 28, 255))

    t_low = (topic or "").lower()
    if "manchester utd" in t_low or "man utd" in t_low or "united" in t_low:
        spotlight_hook = "မန်ယူအသင်းရဲ့ ဖိအားအောက်က ရုန်းအားကို ကြည့်ရမလား"
    elif "arsenal" in t_low:
        spotlight_hook = "အဝေးကွင်းမှာ Arsenal ရဲ့ ခြေစွမ်း မှန်ပါ့မလား"
    elif "chelsea" in t_low:
        spotlight_hook = "Chelsea အတွက် ဒီပွဲက အမှားခံမယ့်ပွဲလား"
    elif "liverpool" in t_low:
        spotlight_hook = "Liverpool ရဲ့ တိုက်စစ်အရှိန် ဆက်ထိန်းနိုင်မလား"
    else:
        hook_map = {
            "predictions": "ဒီညပွဲစဉ်တွေထဲ ဘယ်အသင်း ဇာတ်လမ်းပြောင်းမလဲ?",
            "preview": "အဓိကအချက်က ဒီနေရာမှာ ရှိနေတယ်",
            "post": "ပွဲအပြီးမှာ အငြင်းပွားစရာ ဖြစ်လာတဲ့ အချက်",
            "banter": "တစ်ခွန်းတည်းနဲ့ ပွဲဆူသွားစေမယ့် အချက်",
            "breaking": "အခုပဲ ထွက်လာတဲ့ အရေးပါတဲ့ အပြောင်းအလဲ",
            "transfers": "ဒီအပြောင်းအရွှေ့က ဘာကို ပြောင်းလဲစေမလဲ?",
        }
        spotlight_hook = hook_map.get(mode_norm, "ဒီအကြောင်းအရာမှာ ဘယ်သူ မှန်မလဲ?")
    chosen_hook = spotlight_hook if (not hook_line or any(k in (hook_line or "").lower() for k in ("today", "tomorrow", "league", "cup", "http", "ဘယ်အသင်းတွေ မှန်မယ်"))) else hook_line.strip()
    clean_hook = re.sub(r"\s+", " ", chosen_hook)[:52]
    has_my = bool(re.search(r"[\u1000-\u109F]", clean_hook))
    if has_my and not _supports_myanmar_font(f_hook):
        clean_hook = re.sub(r"\s+", " ", re.sub(r"[^\x20-\x7E]+", " ", clean_hook)).strip() or "Match Spotlight"
        has_my = False

    words, lines_h, cur = clean_hook.split(), [], ""
    lim = 26 if has_my else 38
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

    y_h = target_h - 138
    for ln in lines_h[:2]:
        lw, lh = _measure_text_box(odraw, ln, f_hook)
        box_w = min(target_w - 64, 56 + lw)
        odraw.rounded_rectangle([32, y_h - 6, 32 + box_w, y_h + lh + 10], radius=10, fill=(7, 11, 18, 242), outline=(*accent, 220), width=2)
        odraw.text((44, y_h), ln, font=f_hook, fill=(254, 240, 138, 255))
        y_h += lh + 18

    if spot.get("home") and spot.get("away"):
        sub_pill = f"{spot['home']} vs {spot['away']}"
        sw, sh = _measure_text_box(odraw, sub_pill, f_badge)
        odraw.rounded_rectangle([32, 24, 56 + sw, 24 + sh + 12], radius=8, fill=(10, 15, 26, 215), outline=(*accent, 210), width=2)
        odraw.text((44, 29), sub_pill, font=f_badge, fill=(248, 250, 252, 255))

    out_buf = io.BytesIO()
    Image.alpha_composite(base_rgba, overlay).convert("RGB").save(out_buf, format="JPEG", quality=89, optimize=True)
    return out_buf.getvalue()

def _clean_sports_output_text(text: str) -> str:
    txt = (text or "").strip()
    if not txt:
        return ""
    txt = re.sub(r"\*\*+", "", txt)
    txt = re.sub(r"\s*\[(?:Verified|Deduced|Unverified)\]\s*", " ", txt, flags=re.IGNORECASE)
    txt = re.sub(r"[\u0E00-\u0E7F]+", "", txt)
    txt = re.sub(r"[\u0300-\u036F\u1AB0-\u1AFF\u1DC0-\u1DFF]+", "", txt)
    txt = re.sub(r"စტטיအရ", "Stats အရ", txt)
    txt = re.sub(r"(?m)^(\s*•?\s*)ခန့်မှန်းရလဒ်:", r"\1ခန့်မှန်းရလဒ်:", txt)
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


def _build_media_package(topic: str, platforms: list[str], bundle: dict, mode: str = "preview") -> dict:
    now_str = _now_mm_str()
    today_mm = bundle.get("today_mm") or _now_mm_dt().strftime("%Y-%m-%d")
    yest_mm = bundle.get("yesterday_mm") or (_now_mm_dt() - timedelta(days=1)).strftime("%Y-%m-%d")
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
            f"လက်ရှိ မြန်မာစံတော်ချိန်ရက်စွဲမှာ ({today_mm}) ဖြစ်ပြီး ယမန်နေ့ရက်စွဲမှာ ({yest_mm}) ဖြစ်သည်။\n"
            f"ဖော်ပြရမယ့် အချိန်အပိုင်းအခြားမှာ မြန်မာစံတော်ချိန် (MMT +06:30) အရ ယမန်နေ့ ({yest_mm}) ည 6:00 (18:00 MMT) မှ စတင်၍ ယနေ့ ({today_mm}) မနက် 7:00 (07:00 MMT) အတွင်း ပြီးဆုံးခဲ့သော (Full Time / FT / PEN) ပွဲစဉ်များသာ ဖြစ်သည်။\n"
            f"ယနေ့ ({today_mm}) မနက် 7:00 (07:00 MMT) နောက်ပိုင်း ပြီးဆုံး/ကန်ခဲ့သော ပွဲများကို ထည့်မရေးပါနှင့်။\n"
            f"Verified-Finished-Matches-In-MMT-Window ({yest_mm} 18:00 MMT မှ {today_mm} 07:00 MMT) ထဲတွင် ပြီးဆုံးခဲ့သည့် ပွဲများ ပါရှိလျှင် ထိုပွဲများကိုသာ ဖော်ပြပါ။ ထို window ပြင်ပရှိ ပွဲများ သို့မဟုတ် ရက်စွဲ/အချိန် မကိုက်ညီသော ပွဲများကို လုံးဝ မထည့်ပါနှင့်။\n"
            "အပေါ်နိဒါန်းစာ၊ အောက်သုံးသပ်ချက် section၊ နောက်ဆက်တွဲစာကြောင်း သို့မဟုတ် ရှည်လျားသော စကားပြေများ လုံးဝ မရေးပါနှင့်။\n"
            "အောက်ပါ format အတိုင်းသာ တိတိကျကျ ဖော်ပြပါ:\n"
            "📊 ယမန်နေ့ <League/Cup Name> ပွဲပြီးရလဒ်များ\n\n"
            "• Home Team X - Y Away Team\n"
            "- ပေါက်ဈေး: 1.62 / 4.42 / 4.90\n\n"
            "စည်းမျဉ်းများ:\n"
            "- ဂိုးသွင်းသူ (⚽)၊ Assist၊ အနီကတ် (🟥) နှင့် သုံးသပ်ချက် section များကို လုံးဝ မထည့်ပါနှင့်။\n"
            "- ပေါက်ဈေး ကို 1 / X / 2 ဈေးကိန်းဂဏန်း ၃ ခု တွေ့ရှိလျှင် '- ပေါက်ဈေး: X.XX / Y.YY / Z.ZZ' ဟု ရေးပါ (မတွေ့လျှင် '- ပေါက်ဈေး: မတွေ့ရှိပါ')။\n"
            "- အသင်းနာမည်များကို English အတိုင်းသာ ရေးပါ။"
        ),
        "predictions": (
            f"ဘောလုံးပွဲ ခန့်မှန်းချက်များ ကဏ္ဍအတွက် မြန်မာစံတော်ချိန် လက်ရှိအချိန် ({now_str}) နှင့် prediction window ({bundle.get('prediction_window') or f'{today_mm} 18:00 MMT -> {tomorrow_mm} 07:00 MMT'}) တို့ကို တိတိကျကျ အသုံးပြုပါ။ "
            f"today ခေါ်ရင် ယနေ့ ({today_mm}) ညဦး/ညနက်ပွဲများနှင့် နောက်တစ်နေ့ ({tomorrow_mm}) မနက်အစောပိုင်းပွဲများကို တစ်စုတည်း ပေါင်းဖော်ပြပါ။ "
            f"tomorrow ခေါ်ရင် နောက်တစ်နေ့ ({tomorrow_mm}) ညဦး/ညနက်ပွဲများနှင့် ၎င်း၏နောက်တစ်နေ့ မနက်အစောပိုင်းပွဲများကို တစ်စုတည်း ပေါင်းဖော်ပြပါ။ "
            f"[MMT_DATE] tag နှင့် kickoff time မသေချာသော row များကို မရောပါနှင့်။ "
            f"ကန်ပြီးသား FT / Full Time ရလဒ်များကို ဖြုတ်ပြီး MMT kickoff time အစဉ်လိုက် (ညဦး -> ညနက် -> မနက်အစော) စီရေးပါ။ "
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
ယနေ့ MMT ရက်စွဲ (Today): {today_mm}
ယမန်နေ့ MMT ရက်စွဲ (Yesterday): {yest_mm}
နောက်တစ်နေ့ MMT ရက်စွဲ (Tomorrow): {tomorrow_mm}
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
4. စာသားအားလုံး (ခေါင်းစဉ်၊ အချက်အလက်၊ စကားပြေများ) ကို သဘာဝကျပြီး ပရော်ဖက်ရှင်နယ်ဆန်သော မြန်မာဘာသာဖြင့် ရေးပါ။ — English စာပိုဒ်/အသေးစိတ်များ မရေးပါနှင့်။ သို့သော် English နာမည်များ (အသင်းအမည်၊ ကစားသမားအမည်၊ နည်းပြအမည်၊ pundit/analyst အမည်၊ ကွင်းအမည်၊ ပြိုင်ပွဲအမည်၊ channel/broadcast အမည်များ) ကို မြန်မာစာလုံးပေါင်း ဘာသာပြန်/အသံထွက် မရေးပါနှင့်၊ မြန်မာနာမည်နှင့် English နာမည် နှစ်မျိုးတွဲ မရေးပါနှင့်။ English အတိုင်း တစ်မျိုးတည်း တိတိကျကျ ထည့်ရေးပါ။
5. အပိုပြောစကားများ၊ နိဒါန်း/နိဂုံး စကားပိုများနှင့် မလိုအပ်သော စာလုံးများကို လျှော့ချပြီး လိုရင်းထိမိစွာ ရေးပါ။ Selected Mode က preview ဖြစ်မှသာ နောက်ဆုံးတွင် ခန့်မှန်းရလဒ် တစ်ခု ထည့်ပါ။ preview မဟုတ်လျှင် နောက်ဆုံးတွင် ပွဲကြို ခန့်မှန်းရလဒ် လုံးဝ မထည့်ပါနှင့်။
6. ** နှင့် [Verified]/[Deduced]/[Unverified] များ မသုံးပါနှင့်။ 'မောင်' ဟု မသုံးပါနှင့်။ ထိုင်းစာလုံး သို့မဟုတ် စာလုံးပျက်များ လုံးဝ မပါစေရပါ။
7. လက်ရှိ MMT ရက်စွဲ ({today_mm}) နှင့် မကိုက်ညီသော သတင်းဟောင်း၊ ပြီးခဲ့သောလ/ရက်ဟောင်းမှ ဖြစ်စဉ်/ရလဒ်ဟောင်းများကို လုံးဝ မထည့်ပါနှင့်။ breaking mode ဖြစ်လျှင် ယနေ့/မနေ့ (၂၄–၄၈ နာရီအတွင်း) အမှန်တကယ် ဖြစ်ပေါ်နေသော သတင်းများကိုသာ ဖော်ပြပါ။
8. JSON format တစ်ခုတည်းဖြင့် အောက်ပါ key နှစ်ခုသာ ပြန်ဖြေပါ:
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














