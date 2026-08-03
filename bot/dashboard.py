"""
Live dashboard — styled single-message UI with rich progress display.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Optional

from pyrogram import Client
from pyrogram.errors import FloodWait, MessageNotModified
from pyrogram.types import Message

from config import Config
from core.downloader import progress_registry, _registry_lock
from core.uploader import upload_progress, _uplock
from core.state import StateManager
from core.system import disk_usage, is_disk_alert, folder_size
from utils.helpers import (
    human_bytes, human_time_short, styled_progress_bar, percent as pct,
    short, speed_str, SEP,
)
from bot.keyboards import kb_processing

logger = logging.getLogger("dashboard")

dashboard_msg_id: Optional[int] = None
_dashboard_chat_id: Optional[int] = None
_session_start: float = time.time()
_session_bytes: int = 0
_last_text: str = ""


def set_session_bytes(n: int) -> None:
    global _session_bytes
    _session_bytes = n


# ─────────────────────────────────────────────────────────────────────────────
def format_dashboard(state: StateManager) -> str:
    counts  = state.counts()
    paused  = state.settings.get("paused", False)

    completed = counts["completed"]
    failed    = counts["failed"]
    skipped   = counts["skipped"]
    pending   = counts["pending"]
    dl_count  = counts["downloading"]
    up_count  = counts["uploading"]
    total     = counts["total"]
    done      = completed + failed + skipped
    workers   = state.settings["parallel_downloads"]

    L = []

    # ── Header ───────────────────────────────────────────────────────
    dot  = "⏸" if paused else "🟢"
    stat = "𝗣𝗔𝗨𝗦𝗘𝗗" if paused else "𝗥𝗨𝗡𝗡𝗜𝗡𝗚"
    L.append(f"❖ 𝗬𝗧 𝗕𝗔𝗖𝗞𝗨𝗣 𝗠𝗔𝗡𝗔𝗚𝗘𝗥 ❖")
    L.append(SEP)
    L.append(f"{dot} {stat}  |  ⚡ {workers} workers")

    # ── Overall progress ─────────────────────────────────────────────
    if total > 0:
        pct_n = int(done * 100 / total)
        bar   = styled_progress_bar(done, total, 14)
        L.append("")
        L.append(f"`{bar}` **{pct_n}%**  `{done}/{total}`")

        parts = []
        if completed: parts.append(f"✅ {completed}")
        if failed:    parts.append(f"❌ {failed}")
        if pending:   parts.append(f"⏳ {pending}")
        if dl_count:  parts.append(f"⬇ {dl_count}")
        if up_count:  parts.append(f"📤 {up_count}")
        if parts:
            L.append("  ".join(parts))
    else:
        L.append("")
        L.append("_Send a YouTube link to start_")

    # ── Active downloads ─────────────────────────────────────────────
    with _registry_lock:
        active_dl = dict(progress_registry)

    if active_dl:
        L.append("")
        L.append(SEP)
        L.append("⬇ 𝗗𝗼𝘄𝗻𝗹𝗼𝗮𝗱𝗶𝗻𝗴")
        for tid, d in list(active_dl.items())[:3]:
            task  = state.get(tid)
            title = short(task.title, 30) if task else tid[:12]
            stage = d.get("stage", "downloading")

            if stage == "postprocessing":
                L.append(f"⋄ 𝗙𝗶𝗹𝗲: `{title}`")
                L.append("  ▶ Merging…")
                continue

            dtotal = d.get("total", 0)
            ddone  = d.get("downloaded", 0)
            speed  = d.get("speed", 0)
            eta    = d.get("eta", 0)

            L.append(f"⋄ 𝗙𝗶𝗹𝗲: `{title}`")
            if dtotal > 0:
                bar   = styled_progress_bar(ddone, dtotal, 12)
                pct_s = f"{pct(ddone, dtotal):.0f}%"
                size_done = human_bytes(ddone, True)
                size_tot  = human_bytes(dtotal, True)
                L.append(f"  ⋄ 𝗦𝗶𝘇𝗲: `{size_done} / {size_tot}`")
                spd = speed_str(speed) if speed > 0 else "…"
                eta_s = human_time_short(eta) if eta > 0 else "—"
                L.append(f"  `{bar}` **{pct_s}**")
                L.append(f"  ⚡ {spd}  |  ⏳ {eta_s}")
            else:
                L.append("  ▶ Starting…")

    # ── Active upload ─────────────────────────────────────────────────
    with _uplock:
        up_active = dict(upload_progress)

    if up_active:
        L.append("")
        L.append(SEP)
        L.append("📤 𝗨𝗽𝗹𝗼𝗮𝗱𝗶𝗻𝗴")
        for tid, d in list(up_active.items())[:1]:
            task   = state.get(tid)
            title  = short(task.title, 30) if task else tid[:12]
            utotal = d.get("total", 0)
            ucur   = d.get("current", 0)
            speed  = d.get("speed", 0)
            part   = d.get("part", "1/1")

            L.append(f"⋄ 𝗙𝗶𝗹𝗲: `{title}`")
            if utotal > 0:
                bar   = styled_progress_bar(ucur, utotal, 12)
                pct_s = f"{pct(ucur, utotal):.0f}%"
                size_done = human_bytes(ucur, True)
                size_tot  = human_bytes(utotal, True)
                if part != "1/1":
                    L.append(f"  ⋄ 𝗣𝗮𝗿𝘁: `{part}`")
                L.append(f"  ⋄ 𝗦𝗶𝘇𝗲: `{size_done} / {size_tot}`")
                spd = speed_str(speed) if speed > 0 else "…"
                L.append(f"  `{bar}` **{pct_s}**")
                L.append(f"  ⚡ {spd}")
            else:
                L.append("  ▶ Uploading…")

    # ── Last completed ─────────────────────────────────────────────────
    if completed > 0:
        finished = [t for t in state.all_tasks() if t.status == "completed" and t.finished_at]
        if finished:
            last = max(finished, key=lambda t: t.finished_at)
            ts   = datetime.fromtimestamp(last.finished_at).strftime("%d %b %H:%M")
            L.append("")
            L.append(f"✅ `{short(last.title, 30)}` · `{ts}`")

    # ── Footer ─────────────────────────────────────────────────────────
    du      = disk_usage()
    dl_size = folder_size(Config.DOWNLOAD_DIR)
    L.append("")
    L.append(SEP)
    L.append(f"💾 `{du['percent']}%`  |  `{human_bytes(du['free'], True)}` free  |  📂 `{human_bytes(dl_size, True)}`")

    if is_disk_alert():
        L.append("⚠️ 𝗗𝗶𝘀𝗸 𝗛𝗶𝗴𝗵 — run `/clear`")
    if failed > 0 and dl_count == 0 and up_count == 0 and pending == 0:
        L.append(f"❌ `{failed}` failed — `/resetqueue` to clear")

    return "\n".join(L)


# ─────────────────────────────────────────────────────────────────────────────
async def dashboard_loop(app: Client, stop_event: asyncio.Event, state: StateManager) -> None:
    global dashboard_msg_id, _dashboard_chat_id, _last_text, _session_bytes

    interval   = Config.PROGRESS_INTERVAL
    last_bytes = state.stats.get("bytes_uploaded", 0)
    logger.info("Dashboard loop started (interval=%ds)", interval)

    while not stop_event.is_set():
        await asyncio.sleep(interval)

        cur = state.stats.get("bytes_uploaded", 0)
        if cur > last_bytes:
            _session_bytes = cur
            last_bytes     = cur

        counts = state.counts()
        if (not state.settings.get("paused") and
                counts.get("downloading", 0) + counts.get("uploading", 0) +
                counts.get("downloaded", 0) + counts.get("pending", 0) == 0):
            continue

        text   = format_dashboard(state)
        markup = kb_processing()

        if text == _last_text and dashboard_msg_id:
            continue

        try:
            if dashboard_msg_id and _dashboard_chat_id:
                await app.edit_message_text(
                    chat_id=_dashboard_chat_id,
                    message_id=dashboard_msg_id,
                    text=text,
                    reply_markup=markup,
                )
            else:
                msg: Message = await app.send_message(
                    chat_id=Config.OWNER_ID,
                    text=text,
                    reply_markup=markup,
                )
                dashboard_msg_id   = msg.id
                _dashboard_chat_id = Config.OWNER_ID
                logger.info("Dashboard created (msg_id=%d)", msg.id)
            _last_text = text

        except MessageNotModified:
            _last_text = text
        except FloodWait as fw:
            await asyncio.sleep(fw.value + 1)
        except Exception as exc:
            err = str(exc)
            if "MESSAGE_ID_INVALID" in err:
                dashboard_msg_id   = None
                _dashboard_chat_id = None
                _last_text         = ""
            else:
                logger.error("Dashboard error: %s", exc)

    dashboard_msg_id   = None
    _dashboard_chat_id = None
    logger.info("Dashboard stopped")
