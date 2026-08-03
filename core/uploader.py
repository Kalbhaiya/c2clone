"""
Sequential upload worker: send files to Telegram, handle FloodWait, auto-delete.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from pyrogram import Client
from pyrogram.errors import FloodWait

from config import Config
from core.splitter import needs_split, split_to_zip_parts, cleanup_parts
from core.state import Task, UPLOADING, StateManager
from core.system import safe_delete
from utils.helpers import human_bytes, eta_from_speed, short

logger = logging.getLogger("uploader")

# ---------------------------------------------------------------------------
# Global upload progress registry (for dashboard)
# ---------------------------------------------------------------------------
upload_progress: Dict[str, Dict[str, Any]] = {}
_uplock = threading.Lock()


def _set_upload_progress(task_id: str, data: Dict[str, Any]) -> None:
    with _uplock:
        upload_progress[task_id] = data


def _del_upload_progress(task_id: str) -> None:
    with _uplock:
        upload_progress.pop(task_id, None)


# ---------------------------------------------------------------------------
# Caption builder
# ---------------------------------------------------------------------------

def _fmt_upload_date(raw: str) -> str:
    """Convert YYYYMMDD to DD Mon YYYY."""
    if raw and len(raw) == 8:
        try:
            return datetime.strptime(raw, "%Y%m%d").strftime("%d %b %Y")
        except ValueError:
            pass
    return raw or "—"


def _build_caption(task: Task, video_num: int = 0) -> str:
    """Build Telegram caption with count, quality, title, channel, duration, date, link."""
    from config import quality_label as _qlabel
    title       = task.title or "Untitled"
    channel     = task.channel or "—"
    duration    = task.duration or "—"
    upload_date = _fmt_upload_date(getattr(task, "upload_date", ""))
    url         = task.url
    quality     = getattr(task, "quality", "best")
    q_label     = _qlabel(quality)

    # Header line: #N  |  Quality
    if video_num > 0:
        header = f"**#{video_num}**  |  {q_label}\n"
    else:
        header = f"{q_label}\n"

    return (
        f"{header}"
        f"**{title}**\n\n"
        f"📺 {channel}\n"
        f"⏱ `{duration}`  ·  📅 `{upload_date}`\n"
        f"🔗 {url}"
    )


# ---------------------------------------------------------------------------
# Thumbnail helper
# ---------------------------------------------------------------------------

def _parse_duration_secs(duration_str: str) -> int:
    """Convert 'HH:MM:SS' or 'MM:SS' duration string to integer seconds."""
    if not duration_str or duration_str == "—":
        return 0
    parts = duration_str.strip().split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        elif len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        else:
            return int(parts[0])
    except (ValueError, IndexError):
        return 0


def _get_thumb(task: Task) -> Optional[str]:
    """Return absolute thumb path if the file exists."""
    thumb = getattr(task, "thumb_path", "") or ""
    if not thumb:
        logger.debug("No thumb_path on task %s", task.id)
        return None
    # Resolve to absolute so it works regardless of cwd
    from pathlib import Path as _Path
    p = _Path(thumb).resolve()
    if p.exists() and p.stat().st_size > 0:
        logger.debug("Thumb found: %s (%d B)", p, p.stat().st_size)
        return str(p)
    logger.warning("Thumb file missing at upload time: %s", thumb)
    return None


def _cleanup_thumb(task: Task) -> None:
    """Delete local thumbnail file after upload."""
    thumb = getattr(task, "thumb_path", "") or ""
    if thumb:
        safe_delete(Path(thumb))


# ---------------------------------------------------------------------------
# Single file upload
# ---------------------------------------------------------------------------

async def _upload_single(app: Client, task: Task, caption: str) -> bool:
    """Upload one file as video with progress callback. Returns success."""

    _last = [0, time.monotonic()]

    def progress_cb(current: int, total: int) -> None:
        now   = time.monotonic()
        dt    = now - _last[1] or 0.001
        speed = max(current - _last[0], 0) / dt
        _last[0] = current
        _last[1] = now
        _set_upload_progress(task.id, {
            "current": current,
            "total":   total,
            "speed":   speed,
            "eta":     eta_from_speed(current, total, speed) if speed > 0 else 0,
            "part":    "1/1",
        })

    thumb    = _get_thumb(task)
    duration = _parse_duration_secs(task.duration or "")
    width    = getattr(task, "width", 0) or 0
    height   = getattr(task, "height", 0) or 0

    async def _do_send():
        await app.send_video(
            chat_id=Config.DEST_CHAT_ID,
            video=task.filepath,
            caption=caption,
            thumb=thumb,
            duration=duration if duration > 0 else None,
            width=width if width > 0 else None,
            height=height if height > 0 else None,
            supports_streaming=True,
            progress=progress_cb,
        )

    try:
        await asyncio.wait_for(_do_send(), timeout=3600)  # 1h timeout
        _del_upload_progress(task.id)
        return True
    except asyncio.TimeoutError:
        logger.error("Upload timed out for %s", task.title)
        raise Exception("Upload timed out after 1 hour")
    except FloodWait as fw:
        logger.warning("FloodWait: sleeping %ds", fw.value)
        await asyncio.sleep(fw.value + 1)
        try:
            await asyncio.wait_for(
                app.send_video(
                    chat_id=Config.DEST_CHAT_ID,
                    video=task.filepath,
                    caption=caption,
                    thumb=thumb,
                    duration=duration if duration > 0 else None,
                    supports_streaming=True,
                ),
                timeout=3600,
            )
            _del_upload_progress(task.id)
            return True
        except Exception as exc:
            raise exc
    except Exception:
        raise


# ---------------------------------------------------------------------------
# Split upload
# ---------------------------------------------------------------------------

async def _upload_split(app: Client, task: Task, caption: str) -> bool:
    """Split file into parts and upload each as a document. Returns success."""
    parts       = split_to_zip_parts(task.filepath)
    total_parts = len(parts)
    task.parts  = parts

    try:
        for i, part_path in enumerate(parts, 1):
            part_label = f"{i}/{total_parts}"

            _last = [0, time.monotonic()]

            def progress_cb(current: int, total: int, _lbl=part_label) -> None:
                now   = time.monotonic()
                dt    = now - _last[1] or 0.001
                speed = max(current - _last[0], 0) / dt
                _last[0] = current
                _last[1] = now
                _set_upload_progress(task.id, {
                    "current": current,
                    "total":   total,
                    "speed":   speed,
                    "eta":     0,
                    "part":    _lbl,
                })

            part_caption = f"{caption}\n\n📦 Part {part_label}"
            filename     = Path(part_path).name

            logger.info("Uploading %s (%d/%d)", filename, i, total_parts)

            async def _do_send_doc(_pp=part_path, _cap=part_caption, _fn=filename, _cb=progress_cb):
                await app.send_document(
                    chat_id=Config.DEST_CHAT_ID,
                    document=_pp,
                    caption=_cap,
                    file_name=_fn,
                    progress=_cb,
                )

            try:
                await asyncio.wait_for(_do_send_doc(), timeout=3600)
            except FloodWait as fw:
                logger.warning("FloodWait: sleeping %ds", fw.value)
                await asyncio.sleep(fw.value + 1)
                await app.send_document(
                    chat_id=Config.DEST_CHAT_ID,
                    document=part_path,
                    caption=part_caption,
                    file_name=filename,
                )

        _del_upload_progress(task.id)
        return True

    except Exception as exc:
        logger.error("Split upload failed: %s", exc)
        raise
    finally:
        cleanup_parts(parts)


# ---------------------------------------------------------------------------
# Main upload task
# ---------------------------------------------------------------------------

async def upload_task(app: Client, task: Task, state: StateManager) -> bool:
    """
    Upload a single task to Telegram:
      1. Send thumbnail as a photo (so channel shows it before the video)
      2. Send the video (with thumb attached for the player preview)
    Returns True on success.
    """
    video_num = state.stats.get("completed", 0) + 1
    caption   = _build_caption(task, video_num)

    logger.info("📤 Uploading #%d: %s (%s)", video_num, task.title, human_bytes(task.filesize))

    # --- 1. Send thumbnail as standalone photo first ---
    thumb = _get_thumb(task)
    if thumb:
        try:
            await app.send_photo(
                chat_id=Config.DEST_CHAT_ID,
                photo=thumb,
                caption=f"🖼️ **{task.title}**",
            )
            logger.info("Thumbnail photo sent for %s", task.id)
        except Exception as exc:
            logger.warning("Thumbnail photo send failed (continuing): %s", exc)

    # --- 2. Send video (with thumb for in-player preview) ---
    try:
        if needs_split(task.filepath):
            success = await _upload_split(app, task, caption)
        else:
            success = await _upload_single(app, task, caption)
    except Exception as exc:
        logger.error("Upload failed for %s: %s", task.title, exc)
        state.mark_failed(task, f"Upload: {exc}")
        _del_upload_progress(task.id)
        return False

    if success:
        if os.path.exists(task.filepath):
            safe_delete(Path(task.filepath))
        _cleanup_thumb(task)
        state.mark_completed(task)
        return True

    return False


# ---------------------------------------------------------------------------
# Upload worker loop
# ---------------------------------------------------------------------------

async def upload_worker(
    app: Client,
    stop_event: asyncio.Event,
    state: StateManager,
) -> None:
    """
    Single sequential upload worker: pick next downloaded task, upload it.
    """
    logger.info("Upload worker started")

    while not stop_event.is_set():
        if state.settings.get("paused", False):
            await asyncio.sleep(2)
            continue

        task = state.next_ready_to_upload()
        if task is None:
            await asyncio.sleep(2)
            continue

        state.update_status(task.id, UPLOADING)
        await upload_task(app, task, state)

    logger.info("Upload worker stopped")
