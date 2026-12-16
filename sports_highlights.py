import os
import re
import shutil
import subprocess
import tempfile
from urllib.parse import urljoin

import requests

TELEGRAM_MAX_VIDEO_BYTES = 50 * 1024 * 1024  # 50 MB Telegram Bot API limit
DEFAULT_MAX_SOURCE_MB = int(os.getenv("MAX_HIGHLIGHT_SOURCE_MB", "160"))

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


def extract_direct_media_urls_from_page(page_url: str, timeout: int = 15) -> tuple[str, list[str]]:
    """Lightweight HTML fetch to extract page title and direct .mp4/.m3u8/.webm URLs."""
    if not page_url or not page_url.startswith("http"):
        return "", []

    r = requests.get(page_url, headers=BROWSER_HEADERS, timeout=timeout)
    r.raise_for_status()
    html = r.text or ""

    title_m = re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.I | re.S)
    page_title = re.sub(r"\s+", " ", title_m.group(1)).strip() if title_m else ""

    raw_urls = re.findall(
        r"""https?://[^\s"'<>\\]+?\.(?:mp4|m3u8|webm)(?:\?[^\s"'<>\\]*)?""",
        html,
        flags=re.I,
    )
    cleaned: list[str] = []
    for u in raw_urls:
        full_u = urljoin(page_url, u.replace("&amp;", "&").strip())
        if full_u not in cleaned:
            cleaned.append(full_u)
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


def _compress_video_under_50mb(src_path: str, tmp_dir: str) -> tuple[str | None, str]:
    """Transcode with ffmpeg to lower resolution/bitrate so output stays under 50 MB."""
    if not _has_ffmpeg():
        return None, "ffmpeg is not installed in environment"

    profiles = [
        ("480p_med", "scale=-2:480:force_original_aspect_ratio=decrease", "900k", "96k"),
        ("360p_low", "scale=-2:360:force_original_aspect_ratio=decrease", "600k", "64k"),
    ]
    for name, vf_scale, v_bitrate, a_bitrate in profiles:
        dst_path = os.path.join(tmp_dir, f"tg_{name}.mp4")
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            src_path,
            "-vf",
            vf_scale,
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-b:v",
            v_bitrate,
            "-maxrate",
            v_bitrate,
            "-bufsize",
            "1800k",
            "-c:a",
            "aac",
            "-b:a",
            a_bitrate,
            "-movflags",
            "+faststart",
            dst_path,
        ]
        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)
            if proc.returncode == 0 and os.path.exists(dst_path):
                sz = os.path.getsize(dst_path)
                if 10_000 < sz < TELEGRAM_MAX_VIDEO_BYTES:
                    return dst_path, ""
        except Exception as e:
            print(f"[highlights] ffmpeg {name} error: {e}", flush=True)
            continue

    return None, "Could not compress video below 50 MB"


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
                timeout=120,
            )
        if r.status_code == 200 and (r.json() or {}).get("ok"):
            return True, f"Sent video ({sz_mb} MB) to {chat_id}"
        return False, f"Telegram sendVideo failed ({r.status_code}): {(r.text or '')[:200]}"
    except Exception as e:
        return False, f"Telegram sendVideo error: {type(e).__name__}: {str(e)[:160]}"


def send_highlight_from_page_stateless(
    page_url: str,
    caption: str = "",
    chat_id: str = "",
    bot_token: str = "",
    max_source_mb: int = DEFAULT_MAX_SOURCE_MB,
) -> tuple[bool, str]:
    """
    Stateless pipeline (no database persistence):
    1) Extract direct media URL from highlight page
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
        page_title, media_urls = extract_direct_media_urls_from_page(page_url)
        if not media_urls:
            return False, f"No direct video URL found on page: {page_url}"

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

        return _send_local_mp4_to_telegram(send_path, final_caption, target_chat, token)
    finally:
        # Always clean temporary files so nothing stays on disk
        shutil.rmtree(tmp_dir, ignore_errors=True)
