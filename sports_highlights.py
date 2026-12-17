import os
import re
import shutil
import subprocess
import tempfile
from urllib.parse import urljoin

import requests

TELEGRAM_MAX_VIDEO_BYTES = 50 * 1024 * 1024  # 50 MB Telegram Bot API limit
DEFAULT_MAX_SOURCE_MB = int(os.getenv("MAX_HIGHLIGHT_SOURCE_MB", "300"))

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def _get_tg_channel_id() -> str:
    for k in ("SPORTS_TG_CHANNEL_ID", "TG_CHANNEL_ID", "TELEGRAM_CHANNEL_ID"):
        val = (os.getenv(k) or "").strip()
        if val:
            return val
    return ""


def _get_bot_token() -> str:
    for k in ("SPORTS_BOT_TOKEN", "MAIN_BOT_TOKEN", "TELEGRAM_BOT_TOKEN"):
        val = (os.getenv(k) or "").strip()
        if val:
            return val
    return ""


def _has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def _extract_media_from_html(html: str, base_url: str) -> list[str]:
    raw_urls = re.findall(
        r"""https?://[^\s"'<>\\]+?\.(?:mp4|m3u8|webm)(?:\?[^\s"'<>\\]*)?""",
        html or "",
        flags=re.I,
    )
    cleaned: list[str] = []
    for u in raw_urls:
        full_u = urljoin(base_url, u.replace("&amp;", "&").strip())
        if full_u not in cleaned:
            cleaned.append(full_u)
    return cleaned


def extract_direct_media_urls_from_page_debug(page_url: str, timeout: int = 15) -> tuple[str, list[str], str]:
    """Same as extract_direct_media_urls_from_page, plus a short diagnostic summary."""
    if not page_url or not page_url.startswith("http"):
        return "", [], "invalid url"

    hdrs = dict(BROWSER_HEADERS)
    hdrs["Referer"] = "https://www.dasfootball.com/"
    hdrs = dict(BROWSER_HEADERS)
    hdrs["Referer"] = "https://www.dasfootball.com/"
    r = requests.get(page_url, headers=hdrs, timeout=timeout)
    r.raise_for_status()
    html = r.text or ""

    title_m = re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.I | re.S)
    page_title = re.sub(r"\s+", " ", title_m.group(1)).strip() if title_m else ""

    cleaned = _extract_media_from_html(html, page_url)
    v_cnt = len(re.findall(r"<video\b", html, flags=re.I))
    if_srcs = re.findall(r"""<iframe[^>]+src=["']([^"']+)["']""", html, flags=re.I)

    if not cleaned and if_srcs:
        for src in if_srcs[:4]:
            iframe_url = urljoin(page_url, src.replace("&amp;", "&").strip())
            if not iframe_url.startswith("http"):
                continue
            try:
                ihdrs = dict(BROWSER_HEADERS)
                ihdrs["Referer"] = page_url
                ir = requests.get(iframe_url, headers=ihdrs, timeout=10)
                if ir.status_code == 200 and ir.text:
                    for mu in _extract_media_from_html(ir.text, iframe_url):
                        if mu not in cleaned:
                            cleaned.append(mu)
                    if cleaned:
                        break
            except Exception:
                continue

    diag = f"bytes={len(html)}, videos={v_cnt}, iframes={len(if_srcs)}"
    return page_title, cleaned, diag


def extract_direct_media_urls_from_page(page_url: str, timeout: int = 15) -> tuple[str, list[str]]:
    """Lightweight HTML fetch to extract page title and direct .mp4/.m3u8/.webm URLs (including inside iframes)."""
    if not page_url or not page_url.startswith("http"):
        return "", []

    r = requests.get(page_url, headers=BROWSER_HEADERS, timeout=timeout)
    r.raise_for_status()
    html = r.text or ""

    title_m = re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.I | re.S)
    page_title = re.sub(r"\s+", " ", title_m.group(1)).strip() if title_m else ""

    cleaned = _extract_media_from_html(html, page_url)
    if cleaned:
        return page_title, cleaned

    # Fallback: inspect iframe embeds for direct media URLs
    iframe_srcs = re.findall(r"""<iframe[^>]+src=["']([^"']+)["']""", html, flags=re.I)
    for src in iframe_srcs[:4]:
        iframe_url = urljoin(page_url, src.replace("&amp;", "&").strip())
        if not iframe_url.startswith("http"):
            continue
        try:
            ir = requests.get(iframe_url, headers=BROWSER_HEADERS, timeout=10)
            if ir.status_code == 200 and ir.text:
                for mu in _extract_media_from_html(ir.text, iframe_url):
                    if mu not in cleaned:
                        cleaned.append(mu)
                if cleaned:
                    break
        except Exception:
            continue

    return page_title, cleaned

def _probe_remote_video(url: str) -> tuple[bool, int | None, str]:
    """Check if URL looks like a downloadable/playable video and estimate size in bytes."""
    content_type = ""
    size_bytes: int | None = None
    try:
        hr = requests.head(url, headers=BROWSER_HEADERS, timeout=10, allow_redirects=True)
        content_type = (hr.headers.get("Content-Type") or "").lower()
        clen = (hr.headers.get("Content-Length") or "").strip()
        if clen.isdigit():
            size_bytes = int(clen)
    except Exception:
        pass

    if size_bytes is None:
        try:
            rg_headers = dict(BROWSER_HEADERS)
            rg_headers["Range"] = "bytes=0-1023"
            gr = requests.get(url, headers=rg_headers, timeout=10, allow_redirects=True, stream=True)
            if not content_type:
                content_type = (gr.headers.get("Content-Type") or "").lower()
            crange = (gr.headers.get("Content-Range") or "").strip()
            clen2 = (gr.headers.get("Content-Length") or "").strip()
            if "/" in crange:
                tot_s = crange.split("/")[-1].strip()
                if tot_s.isdigit():
                    size_bytes = int(tot_s)
            elif gr.status_code == 200 and clen2.isdigit():
                size_bytes = int(clen2)
            gr.close()
        except Exception:
            pass

    low_u = url.lower()
    looks_video = (
        "video/" in content_type
        or "mpegurl" in content_type
        or ".mp4" in low_u
        or ".m3u8" in low_u
        or ".webm" in low_u
    )
    return looks_video, size_bytes, content_type


def _download_to_temp_mp4(url: str, tmp_dir: str, max_source_mb: int = DEFAULT_MAX_SOURCE_MB) -> tuple[str | None, str]:
    """Stream-download remote video to /tmp with strict source size cap."""
    max_bytes = max(20, max_source_mb) * 1024 * 1024
    out_path = os.path.join(tmp_dir, "raw_highlight.mp4")
    downloaded = 0
    try:
        with requests.get(url, headers=BROWSER_HEADERS, timeout=30, allow_redirects=True, stream=True) as r:
            r.raise_for_status()
            clen = (r.headers.get("Content-Length") or "").strip()
            if clen.isdigit() and int(clen) > max_bytes:
                return None, f"Source video too large ({int(clen) // (1024 * 1024)} MB > {max_source_mb} MB cap)"

            with open(out_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=256 * 1024):
                    if not chunk:
                        continue
                    downloaded += len(chunk)
                    if downloaded > max_bytes:
                        f.close()
                        if os.path.exists(out_path):
                            os.remove(out_path)
                        return None, f"Exceeded {max_source_mb} MB source cap while streaming"
                    f.write(chunk)

        if not os.path.exists(out_path) or os.path.getsize(out_path) < 10_000:
            return None, "Downloaded video file is empty or too small"
        return out_path, ""
    except Exception as e:
        return None, f"Download error: {type(e).__name__}: {str(e)[:140]}"


def _probe_duration_seconds(src_path: str) -> float:
    probe_bin = shutil.which("ffprobe")
    if not probe_bin:
        return 0.0
    cmd = [
        probe_bin,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        src_path,
    ]
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=10).decode("utf-8", errors="ignore").strip()
        val = float(out)
        return val if val > 0 else 0.0
    except Exception:
        return 0.0


def _cut_segments_stream_copy(src_path: str, tmp_dir: str, seg_len: int, count: int = 4) -> str | None:
    duration = _probe_duration_seconds(src_path)
    if duration <= 0:
        duration = 480.0

    max_start = max(0.0, duration - seg_len)
    if count == 4:
        ratios = [0.12, 0.38, 0.65, 0.88]
    elif count == 3:
        ratios = [0.15, 0.50, 0.82]
    else:
        ratios = [i / max(1, count) for i in range(count)]

    starts: list[float] = []
    for r_pos in ratios:
        raw_start = duration * r_pos
        if r_pos >= 0.80:
            raw_start = max(0.0, raw_start - seg_len)
        starts.append(min(max_start, max(0.0, raw_start)))

    seg_files: list[str] = []
    for idx, st in enumerate(starts):
        seg_out = os.path.join(tmp_dir, f"cut_{seg_len}s_{idx}.mp4")
        cmd = [
            "ffmpeg",
            "-y",
            "-ss",
            f"{st:.2f}",
            "-i",
            src_path,
            "-t",
            str(seg_len),
            "-c",
            "copy",
            "-avoid_negative_ts",
            "make_zero",
            seg_out,
        ]
        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
            if proc.returncode == 0 and os.path.exists(seg_out) and os.path.getsize(seg_out) > 10_000:
                seg_files.append(seg_out)
        except Exception as e:
            print(f"[highlights] segment {seg_len}s #{idx} error: {e}", flush=True)
            continue

    if not seg_files:
        return None

    if len(seg_files) == 1:
        return seg_files[0]

    list_path = os.path.join(tmp_dir, f"concat_{seg_len}s.txt")
    with open(list_path, "w", encoding="utf-8") as lf:
        for sf in seg_files:
            safe_p = sf.replace("\\", "/").replace("'", "'\\''")
            lf.write(f"file '{safe_p}'\n")

    merged_out = os.path.join(tmp_dir, f"merged_{seg_len}sx{count}.mp4")
    concat_cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        list_path,
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        merged_out,
    ]
    try:
        proc = subprocess.run(concat_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        if proc.returncode == 0 and os.path.exists(merged_out) and os.path.getsize(merged_out) > 10_000:
            return merged_out
    except Exception as e:
        print(f"[highlights] concat {seg_len}s error: {e}", flush=True)

    return None


def _apply_subtle_watermark(video_path: str, tmp_dir: str) -> str:
    """Overlay a subtle semi-transparent text watermark onto the final video."""
    wm_text = (os.getenv("HIGHLIGHT_WATERMARK_TEXT") or "@thebroadcastermm").strip()
    if not wm_text or not _has_ffmpeg():
        return video_path

    safe_text = wm_text.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
    out_path = os.path.join(tmp_dir, "wm_out.mp4")

    font_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]
    font_opt = ""
    for fp in font_candidates:
        if os.path.exists(fp):
            font_opt = f":fontfile='{fp}'"
            break

    vf_expr = (
        f"drawtext=text='{safe_text}'{font_opt}:"
        "fontcolor=white@0.35:fontsize=20:"
        "x=w-tw-18:y=16"
    )
    cmd = [
        "ffmpeg",
        "-y",
        "-threads",
        "2",
        "-i",
        video_path,
        "-vf",
        vf_expr,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-tune",
        "fastdecode",
        "-crf",
        "26",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        out_path,
    ]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        if proc.returncode == 0 and os.path.exists(out_path):
            sz = os.path.getsize(out_path)
            if 10_000 < sz < TELEGRAM_MAX_VIDEO_BYTES:
                return out_path
        err_tail = (proc.stderr or b"").decode("utf-8", errors="ignore").strip().splitlines()
        print(f"[highlights] watermark skipped (rc={proc.returncode}): {err_tail[-1] if err_tail else ''}", flush=True)
    except Exception as e:
        print(f"[highlights] watermark error: {e}", flush=True)

    return video_path


def _compress_video_under_50mb(src_path: str, tmp_dir: str) -> tuple[str | None, str]:
    """Cut 20s x 4 first; if still >= 50 MB, cut 20s x 3; fallback to 360p fast pass."""
    if not _has_ffmpeg():
        return None, "ffmpeg is not installed in environment"

    # Pass 1: 20s x 4 segments via fast stream copy
    cut_20x4 = _cut_segments_stream_copy(src_path, tmp_dir, seg_len=20, count=4)
    if cut_20x4 and os.path.getsize(cut_20x4) < TELEGRAM_MAX_VIDEO_BYTES:
        return cut_20x4, ""

    # Pass 2: 20s x 3 segments via fast stream copy if still >= 50 MB
    cut_20x3 = _cut_segments_stream_copy(src_path, tmp_dir, seg_len=20, count=3)
    if cut_20x3 and os.path.getsize(cut_20x3) < TELEGRAM_MAX_VIDEO_BYTES:
        return cut_20x3, ""

    # Pass 3: Single fast re-encode fallback (360p, 35s timeout)
    dst_path = os.path.join(tmp_dir, "tg_360p_fast.mp4")
    cmd = [
        "ffmpeg",
        "-y",
        "-threads",
        "2",
        "-i",
        src_path,
        "-t",
        "90",
        "-r",
        "24",
        "-vf",
        "scale=-2:360:force_original_aspect_ratio=decrease",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-tune",
        "fastdecode",
        "-b:v",
        "450k",
        "-maxrate",
        "450k",
        "-bufsize",
        "900k",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-movflags",
        "+faststart",
        dst_path,
    ]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=35)
        if proc.returncode == 0 and os.path.exists(dst_path):
            sz = os.path.getsize(dst_path)
            if 10_000 < sz < TELEGRAM_MAX_VIDEO_BYTES:
                return dst_path, ""
    except Exception as e:
        print(f"[highlights] ffmpeg 360p_fast fallback error: {e}", flush=True)

    return None, "Could not bring video below 50 MB even after 30s/20s segment trims"
    
def _send_local_mp4_to_telegram(video_path: str, caption: str, chat_id: str, bot_token: str) -> tuple[bool, str]:
    url = f"https://api.telegram.org/bot{bot_token}/sendVideo"
    sz_mb = round(os.path.getsize(video_path) / (1024 * 1024), 2)
    try:
        with open(video_path, "rb") as vf:
            r = requests.post(
                url,
                data={
                    "chat_id": chat_id,
                    "caption": (caption or "")[:1024],
                    "supports_streaming": "true",
                },
                files={"video": ("highlight.mp4", vf, "video/mp4")},
                timeout=(20, 150),
            )
        if r.status_code == 200 and (r.json() or {}).get("ok"):
            return True, f"Sent video ({sz_mb} MB) to {chat_id}"
        return False, f"Telegram sendVideo failed ({r.status_code}): {(r.text or '')[:200]}"
    except Exception as e:
        return False, f"Telegram sendVideo error: {type(e).__name__}: {str(e)[:160]}"


INDEX_PAGES = [
    "https://www.dasfootball.com/",
    "https://www.dasfootball.com/premier-league-highlights/",
    "https://www.dasfootball.com/la-liga-highlights/",
    "https://www.dasfootball.com/bundesliga-highlights/",
    "https://www.dasfootball.com/serie-a-highlights/",
    "https://www.dasfootball.com/ligue-1-highlights/",
]


def _tokenize_match_query(query: str) -> list[str]:
    cleaned = re.sub(r"[^a-zA-Z0-9\s-]", " ", (query or "").lower())
    stopwords = {"vs", "v", "fc", "cf", "united", "city", "highlights", "highlight", "match", "today", "live"}
    raw_tokens = [t.strip("-") for t in re.split(r"[\s-]+", cleaned) if len(t.strip("-")) >= 2]
    tokens = [t for t in raw_tokens if t not in stopwords]
    return tokens or raw_tokens


def find_highlight_page_url(query: str, timeout: int = 12) -> str:
    """Search Dasfootball index/league pages for a match or team URL matching `query`."""
    q = (query or "").strip()
    if not q:
        return ""
    if q.startswith("http"):
        return q

    tokens = _tokenize_match_query(q)
    if not tokens:
        return ""

    candidates: list[tuple[int, str]] = []
    seen_pages: set[str] = set()

    for idx_url in INDEX_PAGES:
        try:
            r = requests.get(idx_url, headers=BROWSER_HEADERS, timeout=timeout)
            if r.status_code != 200:
                continue
            html = r.text or ""
            for href in re.findall(r"""href=["']([^"']+)["']""", html, flags=re.I):
                full = urljoin(idx_url, href.replace("&amp;", "&").strip())
                base_u = full.split("#")[0]
                if "dasfootball.com" not in base_u:
                    continue
                if "/match/" not in base_u and "-highlights" not in base_u:
                    continue
                if base_u in seen_pages:
                    continue
                seen_pages.add(base_u)

                hay = re.sub(r"[^a-z0-9]+", " ", base_u.lower())
                score = sum(1 for tok in tokens if re.search(rf"\b{re.escape(tok)}\b", hay))
                if score > 0:
                    if "/match/" in base_u:
                        score += 2
                    target_u = base_u if base_u.endswith("#highlights") else f"{base_u.rstrip('/')}/#highlights"
                    candidates.append((score, target_u))
        except Exception:
            continue

    if not candidates:
        return ""

    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def send_highlight_by_query_stateless(
    query: str,
    caption: str = "",
    chat_id: str = "",
    bot_token: str = "",
    max_source_mb: int = DEFAULT_MAX_SOURCE_MB,
) -> tuple[bool, str]:
    """Find matching highlight page by team/match name and deliver video statelessly."""
    target_url = find_highlight_page_url(query)
    if not target_url:
        return False, f"No matching highlight page found for: {query}"
    return send_highlight_from_page_stateless(
        page_url=target_url,
        caption=caption or query,
        chat_id=chat_id,
        bot_token=bot_token,
        max_source_mb=max_source_mb,
    )


def _candidate_page_urls(page_url: str) -> list[str]:
    clean = (page_url or "").strip()
    if not clean:
        return []
    base = clean.split("#", 1)[0].rstrip("/")
    cands: list[str] = []
    if "/match/" in base:
        cands.append(f"{base}/#highlights")
    if clean not in cands:
        cands.append(clean)
    if base and base not in cands:
        cands.append(base)
    return cands


def _extract_media_with_fallback(page_url: str) -> tuple[str, list[str], str]:
    last_title = ""
    last_used = page_url
    for cand_u in _candidate_page_urls(page_url):
        try:
            title, urls, _ = extract_direct_media_urls_from_page_debug(cand_u)
            if title:
                last_title = title
            last_used = cand_u
            if urls:
                return last_title, urls, cand_u
        except Exception:
            continue
    return last_title, [], last_used

def send_highlight_from_page_stateless(
    page_url: str,
    caption: str = "",
    chat_id: str = "",
    bot_token: str = "",
    max_source_mb: int = DEFAULT_MAX_SOURCE_MB,
) -> tuple[bool, str]:
    """
    Stateless pipeline (no database persistence):
    1) Try #highlights first, then fallback to base match URL
    2) Check size/type & enforce source size cap
    3) Compress via ffmpeg if >= 50 MB
    4) Send via Telegram sendVideo and remove all temp files immediately
    """
    target_chat = (chat_id or _get_tg_channel_id()).strip()
    token = (bot_token or _get_bot_token()).strip()
    if not target_chat:
        return False, "Missing Telegram channel chat_id (set SPORTS_TG_CHANNEL_ID)"
    if not token:
        return False, "Missing Telegram bot token"

    tmp_dir = tempfile.mkdtemp(prefix="tg_hl_")
    try:
        clean_low = page_url.lower().split("?", 1)[0]
        if clean_low.endswith((".mp4", ".m3u8", ".webm")):
            page_title = "Match Highlights"
            media_urls = [page_url]
        else:
            last_title = ""
            last_diag = ""
            media_urls: list[str] = []
            for cand_u in _candidate_page_urls(page_url):
                try:
                    t_cand, u_cand, d_cand = extract_direct_media_urls_from_page_debug(cand_u)
                    if t_cand:
                        last_title = t_cand
                    last_diag = d_cand
                    if u_cand:
                        media_urls = u_cand
                        break
                except Exception as e_c:
                    code = getattr(getattr(e_c, "response", None), "status_code", "")
                    last_diag = f"err={type(e_c).__name__}:{code}" if code else f"err={type(e_c).__name__}"
                    continue
            page_title = last_title
            if not media_urls:
                return False, f"No direct video URL found on page: {page_url} ({last_diag})"

        chosen_url = ""
        known_size: int | None = None
        for mu in media_urls:
            looks_v, sz, _ = _probe_remote_video(mu)
            if not looks_v:
                continue
            if sz is not None and sz > max_source_mb * 1024 * 1024:
                continue
            chosen_url = mu
            known_size = sz
            break

        if not chosen_url:
            return False, f"No eligible video within {max_source_mb} MB source cap"

        final_caption = (caption or page_title or "Match Highlights").strip()

        # If direct URL is already a small .mp4 (< 50 MB), send directly by URL first
        if chosen_url.lower().split("?")[0].endswith(".mp4") and known_size is not None and known_size < TELEGRAM_MAX_VIDEO_BYTES:
            r = requests.post(
                f"https://api.telegram.org/bot{token}/sendVideo",
                json={
                    "chat_id": target_chat,
                    "video": chosen_url,
                    "caption": final_caption[:1024],
                    "supports_streaming": True,
                },
                timeout=60,
            )
            if r.status_code == 200 and (r.json() or {}).get("ok"):
                sz_mb = round(known_size / (1024 * 1024), 2)
                return True, f"Sent direct video URL ({sz_mb} MB) to {target_chat}"
            print(f"[highlights] direct URL sendVideo fallback ({r.status_code}): {(r.text or '')[:160]}", flush=True)

        raw_path, dl_err = _download_to_temp_mp4(chosen_url, tmp_dir, max_source_mb=max_source_mb)
        if not raw_path:
            return False, dl_err

        raw_size = os.path.getsize(raw_path)
        send_path = raw_path

        if raw_size >= TELEGRAM_MAX_VIDEO_BYTES:
            comp_path, comp_err = _compress_video_under_50mb(raw_path, tmp_dir)
            if not comp_path:
                return False, comp_err
            send_path = comp_path

        send_path = _apply_subtle_watermark(send_path, tmp_dir)
        return _send_local_mp4_to_telegram(send_path, final_caption, target_chat, token)
    finally:
        # Always clean temporary files so nothing stays on disk
        shutil.rmtree(tmp_dir, ignore_errors=True)






















