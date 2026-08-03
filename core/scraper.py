"""
YouTube channel / playlist scanner using yt-dlp with auth support.
"""

import logging
from pathlib import Path
from typing import Any, Dict, List, Tuple

import yt_dlp

from config import Config
from core.auth import build_base_opts, apply_request_throttle
from utils.helpers import sanitize_filename, classify_url, normalize_channel_url, parse_video_id

logger = logging.getLogger("scraper")


def _parse_items(info: Dict[str, Any]) -> Tuple[str, str, List[Dict[str, Any]]]:
    """Parse yt-dlp info into (channel_name, kind, items)."""
    entries = info.get("entries") or []
    channel = info.get("channel", "") or info.get("uploader", "") or "Unknown"

    if info.get("_type") == "playlist":
        kind = "playlist"
    elif info.get("_type") == "url":
        kind = "video"
    elif entries and info.get("extractor_key") in ("YoutubeTab", "YoutubeChannel"):
        kind = "channel"
    elif entries:
        kind = "playlist"
    else:
        kind = "video"

    items: List[Dict[str, Any]] = []
    for entry in entries:
        vid = entry.get("id") or entry.get("url", "").split("v=")[-1].split("&")[0]
        if not vid or len(vid) != 11:
            continue
        title = entry.get("title", "Untitled")
        if title in ("[Private video]", "[Deleted video]"):
            continue
        duration = entry.get("duration") or entry.get("duration_string") or "?"
        if isinstance(duration, (int, float)):
            duration = _fmt_duration(int(duration))
        items.append({
            "id": vid,
            "url": f"https://youtube.com/watch?v={vid}",
            "title": title,
            "duration": str(duration),
            "channel": channel,
            "upload_date": entry.get("upload_date", ""),
        })

    return channel, kind, items


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def scan(url: str) -> Dict[str, Any]:
    """
    Scan a YouTube URL and return structured result.

    Returns:
        {"type": "channel"|"playlist"|"video", "channel": str,
         "items": [{id, url, title, duration, channel, upload_date}, ...]}
    """
    logger.info("Scanning: %s", url)

    kind = classify_url(url)

    if kind == "video":
        vid = parse_video_id(url)
        if not vid:
            return {"type": "video", "channel": "", "items": []}
        try:
            apply_request_throttle()
            opts = build_base_opts({"skip_download": True})
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            dur = info.get("duration") or 0
            return {
                "type": "video",
                "channel": info.get("uploader") or info.get("channel") or "",
                "items": [{
                    "id": vid,
                    "url": f"https://youtube.com/watch?v={vid}",
                    "title": info.get("title", "Untitled"),
                    "duration": _fmt_duration(int(dur)) if dur else "?",
                    "channel": info.get("uploader", ""),
                    "upload_date": info.get("upload_date", ""),
                    "width": info.get("width", 0) or 0,
                    "height": info.get("height", 0) or 0,
                }],
            }
        except Exception as exc:
            logger.error("Failed to extract single video %s: %s", url, exc)
            return {"type": "video", "channel": "", "items": []}

    # Channel / playlist
    try:
        if kind == "channel":
            url = normalize_channel_url(url)

        apply_request_throttle()
        opts = build_base_opts({
            "extract_flat": True,
            "skip_download": True,
            "ignoreerrors": True,
        })
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)

        channel, kind_out, items = _parse_items(info)
        return {"type": kind_out, "channel": channel, "items": items}

    except Exception as exc:
        logger.error("Scan failed for %s: %s", url, exc)
        raise


def sort_items(items: List[Dict[str, Any]], order: str = "new_old") -> List[Dict[str, Any]]:
    """Sort by upload_date.  'new_old' = newest first, 'old_new' = oldest first."""
    def _date_key(item: Dict) -> str:
        return item.get("upload_date", "")

    if order == "old_new":
        return sorted(items, key=_date_key, reverse=False)
    return sorted(items, key=_date_key, reverse=True)


def generate_txt(items: List[Dict[str, Any]], channel: str, kind: str) -> Path:
    """Generate a .txt listing file. Returns path to saved file."""
    out_dir = Config.DATA_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    safe_channel = sanitize_filename(channel) or "backup"
    filename = f"{safe_channel}_{kind}.txt"
    filepath = out_dir / filename

    lines = [
        "# ==================================",
        f"# BACKUP LIST — {kind.upper()}",
        f"# Channel: {channel}",
        f"# Generated: {_now()}",
        f"# Total Videos: {len(items)}",
        "# ==================================",
        "",
    ]

    for i, item in enumerate(items, 1):
        title = item.get("title", "Untitled")
        dur = item.get("duration", "?")
        url = item.get("url", "")
        lines.append(f"{i}. {title} | ⏱ {dur} | 🔗 {url}")

    text = "\n".join(lines)
    filepath.write_text(text, encoding="utf-8")
    logger.info("Generated txt: %s (%d entries)", filepath.name, len(items))

    return filepath


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fmt_duration(seconds: int) -> str:
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _now() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
