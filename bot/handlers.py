"""
Message and callback-query handlers for the bot.
"""

from __future__ import annotations

import asyncio
import io
import logging
import time
from typing import Optional

from pyrogram import Client, filters
from pyrogram.types import Message, CallbackQuery

from config import Config, quality_label
from core.scraper import scan, sort_items, generate_txt
from core.state import StateManager, PENDING, COMPLETED, FAILED, CANCELLED, SKIPPED
from core.system import disk_report as sys_disk_report, server_report as sys_server_report
from core.auth import auth_status, bot_detection_help
from core.downloader import get_bot_detection_alerted, reset_bot_alert, trigger_cancel
from utils.helpers import (
    human_bytes, human_time, human_time_short, short, parse_video_id, classify_url,
    sanitize_filename, progress_bar, speed_str, SEP,
)
from utils.logger import tail_log
from bot.keyboards import kb_sort, kb_quality, kb_processing, kb_confirm, kb_start, kb_tasks_page, kb_video

logger = logging.getLogger("handlers")

state: Optional[StateManager] = None
stop_event: Optional[asyncio.Event] = None


def setup(state_mgr: StateManager, evt: asyncio.Event) -> None:
    global state, stop_event
    state = state_mgr
    stop_event = evt


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------

def owner_only(_, __, msg: Message) -> bool:
    return msg.from_user is not None and msg.from_user.id == Config.OWNER_ID

owner_filter = filters.create(owner_only)

YT_PATTERN = r"(https?://)?(www\.)?(youtube\.com|youtu\.be)/(watch\?v=|[a-zA-Z0-9_-]{11}|@[a-zA-Z0-9_.-]+|playlist\?list=|channel/|c/|shorts/)"

def yt_url(_, __, msg: Message) -> bool:
    import re
    return bool(re.search(YT_PATTERN, msg.text or ""))

yt_filter = filters.create(yt_url)


# ---------------------------------------------------------------------------
# /start
# ---------------------------------------------------------------------------

@Client.on_message(filters.command("start") & owner_filter)
async def cmd_start(client: Client, message: Message):
    await message.reply(
        f"❖ **𝗬𝗧 𝗕𝗮𝗰𝗸𝘂𝗽 𝗕𝗼𝘁**\n"
        f"{SEP}\n"
        f"Send a YouTube link to begin:\n"
        f"⋄ Single video  ⋄ Playlist  ⋄ Channel\n\n"
        f"**📋 Queue**\n"
        f"`/status` — queue overview\n"
        f"`/tasks` — list tasks\n"
        f"`/cancel <id>` — cancel a task\n"
        f"`/pause` · `/resume` — pause / resume\n"
        f"`/clear` — remove finished tasks\n"
        f"`/resetqueue` — cancel all active\n"
        f"`/setparallel <1-5>` — parallel workers\n\n"
        f"**🖥 System**\n"
        f"`/diskspace` — disk usage\n"
        f"`/serverinfo` — CPU, RAM, uptime\n"
        f"`/logs` — last 40 log lines\n"
        f"`/purge <n>` — delete last N messages\n\n"
        f"**🔐 Auth**\n"
        f"`/cookies` — upload cookies.txt\n"
        f"`/authstatus` — auth state\n"
        f"`/ytdlpupdate` — update yt-dlp",
        reply_markup=kb_start(),
    )


# ---------------------------------------------------------------------------
# /status
# ---------------------------------------------------------------------------

@Client.on_message(filters.command("status") & owner_filter)
async def cmd_status(client: Client, message: Message):
    c      = state.counts()
    paused = state.settings.get("paused", False)
    pq     = state.settings["parallel_downloads"]
    total  = c["total"]
    done   = c["completed"] + c["failed"] + c["skipped"] + c["cancelled"]

    dot    = "⏸" if paused else "🟢"
    stat   = "𝗣𝗔𝗨𝗦𝗘𝗗" if paused else "𝗥𝗨𝗡𝗡𝗜𝗡𝗚"

    if total > 0:
        from utils.helpers import styled_progress_bar
        pct  = int(done * 100 / total)
        bar  = styled_progress_bar(done, total, 14)
        summary = f"`{bar}` **{pct}%**  `{done}/{total}`"
    else:
        summary = "_Queue is empty_"

    text = (
        f"❖ **𝗤𝘂𝗲𝘂𝗲 𝗦𝘁𝗮𝘁𝘂𝘀**\n"
        f"{SEP}\n"
        f"{dot} {stat}  |  ⚡ {pq} workers\n\n"
        f"{summary}\n\n"
        f"✅ `{c['completed']}`  ❌ `{c['failed']}`  ⏳ `{c['pending']}`\n"
        f"⬇ `{c['downloading']}`  📤 `{c['uploading']}`  🚫 `{c['cancelled']}`\n"
        f"{SEP}"
    )
    await message.reply(text, reply_markup=kb_processing())


# ---------------------------------------------------------------------------
# /tasks
# ---------------------------------------------------------------------------

@Client.on_message(filters.command("tasks") & owner_filter)
async def cmd_tasks(client: Client, message: Message):
    tasks = state.all_tasks()
    active_tasks = [t for t in tasks if t.status in ("pending", "downloading", "downloaded", "uploading")]
    other_tasks  = [t for t in tasks if t.status not in ("pending", "downloading", "downloaded", "uploading")]
    ordered      = active_tasks + other_tasks

    if not ordered:
        await message.reply("_Queue is empty._")
        return

    total = len(ordered)
    text  = (
        f"❖ **𝗧𝗮𝘀𝗸 𝗟𝗶𝘀𝘁**\n"
        f"{SEP}\n"
        f"⋄ Active: `{len(active_tasks)}`  |  Total: `{total}`\n"
        f"_Tap ❌ to cancel a task_"
    )
    await message.reply(text, reply_markup=kb_tasks_page(ordered, page=0))


# ---------------------------------------------------------------------------
# /diskspace
# ---------------------------------------------------------------------------

@Client.on_message(filters.command("diskspace") & owner_filter)
async def cmd_diskspace(client: Client, message: Message):
    await message.reply(sys_disk_report())


# ---------------------------------------------------------------------------
# /serverinfo
# ---------------------------------------------------------------------------

@Client.on_message(filters.command("serverinfo") & owner_filter)
async def cmd_serverinfo(client: Client, message: Message):
    await message.reply(sys_server_report())


# ---------------------------------------------------------------------------
# /logs
# ---------------------------------------------------------------------------

@Client.on_message(filters.command("logs") & owner_filter)
async def cmd_logs(client: Client, message: Message):
    args         = message.text.split(maxsplit=1)
    level_filter = None
    if len(args) > 1:
        lvl = args[1].strip().upper()
        if lvl in ("ERROR", "WARNING", "WARN", "INFO", "DEBUG"):
            level_filter = lvl if lvl != "WARN" else "WARNING"

    log_text = tail_log(Config.DATA_DIR, lines=40, level=level_filter)
    label    = f" (filter: {level_filter})" if level_filter else ""

    if len(log_text) <= 3800:
        await message.reply(f"**Logs**{label}\n```\n{log_text}\n```")
    else:
        buf      = io.BytesIO(log_text.encode("utf-8"))
        buf.name = "logs.txt"
        await message.reply_document(buf, caption=f"Logs{label}")


# ---------------------------------------------------------------------------
# /cookies
# ---------------------------------------------------------------------------

@Client.on_message(filters.command("cookies") & owner_filter)
async def cmd_cookies(client: Client, message: Message):
    await message.reply(
        f"❖ **𝗨𝗽𝗹𝗼𝗮𝗱 𝗖𝗼𝗼𝗸𝗶𝗲𝘀**\n"
        f"{SEP}\n"
        f"1. Install _Get cookies.txt LOCALLY_ extension\n"
        f"2. Open YouTube while logged in\n"
        f"3. Export `cookies.txt` from the extension\n"
        f"4. **Reply to this message** with the file\n\n"
        f"⚠️ File must be named `cookies.txt`"
    )


@Client.on_message(filters.document & owner_filter & filters.reply)
async def on_cookies_upload(client: Client, message: Message):
    if not message.reply_to_message:
        return

    reply_text = message.reply_to_message.text or ""
    if "Upload" not in reply_text and "cookies" not in reply_text and "𝗖𝗼𝗼𝗸𝗶𝗲𝘀" not in reply_text:
        return

    doc = message.document
    if not doc or not doc.file_name:
        return
    if not doc.file_name.endswith(".txt"):
        await message.reply("❌ Please upload a `.txt` file.")
        return

    cookies_path = Config.DATA_DIR / "cookies.txt"
    try:
        await client.download_media(message, file_name=str(cookies_path))
    except Exception as exc:
        await message.reply(f"❌ Failed to save file: `{exc}`")
        return

    first_line = ""
    try:
        first_line = cookies_path.read_text(encoding="utf-8").split("\n")[0].strip()
    except Exception:
        pass

    if not first_line.startswith("# Netscape HTTP Cookie File"):
        await message.reply("⚠️ File doesn't look like a valid cookies.txt.")

    Config.COOKIES_PATH = str(cookies_path)
    reset_bot_alert()

    await message.reply(
        f"✅ **𝗖𝗼𝗼𝗸𝗶𝗲𝘀 𝗟𝗼𝗮𝗱𝗲𝗱**\n"
        f"{SEP}\n"
        f"⋄ Size: `{cookies_path.stat().st_size:,}` bytes\n"
        f"⋄ Run `/authstatus` to verify"
    )
    logger.info("Cookies uploaded, saved to %s", cookies_path)


# ---------------------------------------------------------------------------
# /authstatus
# ---------------------------------------------------------------------------

@Client.on_message(filters.command("authstatus") & owner_filter)
async def cmd_authstatus(client: Client, message: Message):
    s         = auth_status()
    help_text = bot_detection_help() if "No auth" in s else ""
    await message.reply(f"**Auth Status**\n\n{s}\n\n{help_text}".strip())


# ---------------------------------------------------------------------------
# /ytdlpupdate
# ---------------------------------------------------------------------------

@Client.on_message(filters.command("ytdlpupdate") & owner_filter)
async def cmd_ytdlpupdate(client: Client, message: Message):
    import subprocess
    import sys
    wait_msg = await message.reply("⏳ Updating yt-dlp…")
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp"],
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode == 0:
            import importlib
            import yt_dlp
            importlib.reload(yt_dlp)
            version = getattr(yt_dlp, "__version__", "unknown")
            await wait_msg.edit(f"✅ **yt-dlp updated** → `{version}`")
            logger.info("yt-dlp updated to %s", version)
        else:
            await wait_msg.edit(f"❌ Update failed:\n```\n{result.stderr[-300:]}\n```")
    except Exception as exc:
        await wait_msg.edit(f"❌ Error: `{exc}`")


# ---------------------------------------------------------------------------
# /purge
# ---------------------------------------------------------------------------

@Client.on_message(filters.command("purge") & owner_filter)
async def cmd_purge(client: Client, message: Message):
    args = message.text.split()
    n    = 100
    if len(args) > 1:
        try:
            n = int(args[1])
        except ValueError:
            await message.reply("❌ Usage: `/purge 100`")
            return

    n = min(max(n, 1), 500)
    from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    await message.reply(
        f"🗑 Delete last **{n}** messages?",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("✓ Yes", callback_data=f"purge_confirm_{n}"),
            InlineKeyboardButton("✕ Cancel", callback_data="confirm_no"),
        ]]),
    )


# ---------------------------------------------------------------------------
# /resetqueue
# ---------------------------------------------------------------------------

@Client.on_message(filters.command("resetqueue") & owner_filter)
async def cmd_resetqueue(client: Client, message: Message):
    counts = state.counts()
    total  = counts["total"]
    if total == 0:
        await message.reply("_Queue is already empty._")
        return
    active = counts["pending"] + counts["downloading"] + counts["downloaded"] + counts["uploading"]
    await message.reply(
        f"⚠️ Cancel all **{active}** active tasks?\n_(failed/completed stay in log)_",
        reply_markup=kb_confirm("resetqueue"),
    )


# ---------------------------------------------------------------------------
# /pause / /resume
# ---------------------------------------------------------------------------

@Client.on_message(filters.command("pause") & owner_filter)
async def cmd_pause(client: Client, message: Message):
    state.settings["paused"] = True
    state.mark_dirty()
    await message.reply("⏸ **Paused** — `/resume` to continue.")


@Client.on_message(filters.command("resume") & owner_filter)
async def cmd_resume(client: Client, message: Message):
    state.settings["paused"] = False
    state.mark_dirty()
    await message.reply("▶️ **Resumed.**")


# ---------------------------------------------------------------------------
# /cancel <video_id | url>
# ---------------------------------------------------------------------------

@Client.on_message(filters.command("cancel") & owner_filter)
async def cmd_cancel(client: Client, message: Message):
    args   = message.text.split(maxsplit=1)
    target = args[1].strip() if len(args) > 1 else ""

    if not target and message.reply_to_message:
        target = message.reply_to_message.text or ""

    vid = parse_video_id(target) or (target.strip() if len(target) <= 16 else "")
    if not vid:
        await message.reply("❌ Provide a video URL or ID.\nExample: `/cancel dQw4w9WgXcQ`")
        return

    task = state.get(vid)
    if not task:
        await message.reply(f"❌ No task found for `{vid}`.")
        return

    trigger_cancel(vid)
    removed = state.cancel_and_remove(vid)
    await message.reply(f"🚫 Cancelled: `{short((removed or task).title, 40)}`")


# ---------------------------------------------------------------------------
# /setparallel
# ---------------------------------------------------------------------------

@Client.on_message(filters.command("setparallel") & owner_filter)
async def cmd_setparallel(client: Client, message: Message):
    args = message.text.split()
    if len(args) < 2:
        await message.reply(f"Usage: `/setparallel 3` (current: `{state.settings['parallel_downloads']}`)")
        return
    try:
        n = int(args[1])
    except ValueError:
        await message.reply("❌ Provide a number 1–5.")
        return
    if n < 1 or n > 5:
        await message.reply("❌ Must be 1–5.")
        return
    state.settings["parallel_downloads"] = n
    state.mark_dirty()
    await message.reply(f"⚡ Parallel downloads → `{n}`")


# ---------------------------------------------------------------------------
# /setchannel  /setgroup
# ---------------------------------------------------------------------------

@Client.on_message(filters.command(["setchannel", "setgroup"]) & owner_filter)
async def cmd_setchannel(client: Client, message: Message):
    """Set the current chat as the upload destination."""
    chat       = message.chat
    chat_id    = chat.id
    chat_title = getattr(chat, "title", None) or "Private Chat"
    chat_type  = str(getattr(chat, "type", "")).replace("ChatType.", "")

    # Update runtime config immediately
    Config.DEST_CHAT_ID = chat_id

    # Persist in state so it survives restarts
    state.settings["dest_chat_id"]    = chat_id
    state.settings["dest_chat_title"] = chat_title
    state.mark_dirty()

    await message.reply(
        f"✅ **𝗗𝗲𝘀𝘁𝗶𝗻𝗮𝘁𝗶𝗼𝗻 𝗦𝗲𝘁!**\n"
        f"{SEP}\n"
        f"⋄ 𝗡𝗮𝗺𝗲: **{chat_title}**\n"
        f"⋄ 𝗜𝗗: `{chat_id}`\n"
        f"⋄ 𝗧𝘆𝗽𝗲: `{chat_type}`\n"
        f"{SEP}\n"
        f"All uploads will now go to this chat.\n"
        f"_Setting saved — survives restarts._"
    )
    logger.info("Dest chat set to %d (%s)", chat_id, chat_title)


# ---------------------------------------------------------------------------
# /destinfo — show current destination
# ---------------------------------------------------------------------------

@Client.on_message(filters.command("destinfo") & owner_filter)
async def cmd_destinfo(client: Client, message: Message):
    dest_id    = Config.DEST_CHAT_ID
    dest_title = state.settings.get("dest_chat_title", "—")
    await message.reply(
        f"📍 **Current Destination**\n"
        f"{SEP}\n"
        f"⋄ 𝗜𝗗: `{dest_id}`\n"
        f"⋄ 𝗡𝗮𝗺𝗲: {dest_title}\n"
        f"Use `/setchannel` in any chat to change it."
    )


# ---------------------------------------------------------------------------
# /clear
# ---------------------------------------------------------------------------

@Client.on_message(filters.command("clear") & owner_filter)
async def cmd_clear(client: Client, message: Message):
    c        = state.counts()
    finished = c.get("completed", 0) + c.get("failed", 0) + c.get("cancelled", 0) + c.get("skipped", 0)
    if finished == 0:
        await message.reply("_No finished tasks to clear._")
        return
    await message.reply(
        f"🗑 Clear `{finished}` finished tasks?",
        reply_markup=kb_confirm("clear"),
    )


# ---------------------------------------------------------------------------
# YouTube URL handler
# ---------------------------------------------------------------------------

_scanned_items_cache: dict = {}


@Client.on_message(filters.regex(YT_PATTERN) & owner_filter)
async def on_youtube_url(client: Client, message: Message):
    url  = message.text.strip().split()[0]
    kind = classify_url(url)
    logger.info("Received %s URL: %s", kind, url)

    if kind == "video":
        await _handle_video(client, message, url)
    else:
        await _handle_scan(client, message, url, kind)


async def _handle_video(client: Client, message: Message, url: str):
    """Single video: fetch info, show quality selector, then add to queue on Start."""
    vid = parse_video_id(url)
    if not vid:
        await message.reply("❌ Could not extract video ID.")
        return

    status_msg = await message.reply("⏳ _Fetching video info…_")

    try:
        result = await scan(url)
    except Exception as exc:
        await status_msg.edit(f"❌ Scan failed: `{exc}`")
        return

    if not result["items"]:
        await status_msg.edit("❌ Could not fetch video info.")
        return

    item    = result["items"][0]
    title   = item.get("title", "Unknown")
    dur     = item.get("duration", "—")
    channel = result.get("channel") or "—"

    # Cache for action_start
    _scanned_items_cache[message.chat.id] = {
        "items":   result["items"],
        "channel": channel,
        "kind":    "video",
    }

    current_q = state.settings.get("quality", "best")
    q_label   = quality_label(current_q)

    await status_msg.edit(
        f"📹 **{title}**\n"
        f"{SEP}\n"
        f"⋄ 𝗖𝗵𝗮𝗻𝗻𝗲𝗹: {channel}\n"
        f"⋄ 𝗗𝘂𝗿𝗮𝘁𝗶𝗼𝗻: `{dur}`\n"
        f"⋄ 𝗤𝘂𝗮𝗹𝗶𝘁𝘆: `{q_label}`\n"
        f"{SEP}\n"
        f"_Select quality or tap Start_",
        reply_markup=kb_video(),
    )


async def _handle_scan(client: Client, message: Message, url: str, kind: str):
    """Channel/playlist: scan and present sort/quality options."""
    status_msg = await message.reply(f"⏳ _Scanning {kind}…_")

    try:
        result = await scan(url)
    except Exception as exc:
        await status_msg.edit(f"❌ Scan failed: `{exc}`")
        return

    items   = result["items"]
    channel = result["channel"]

    if not items:
        await status_msg.edit("❌ No videos found.")
        return

    _scanned_items_cache[message.chat.id] = {
        "items":   items,
        "channel": channel,
        "kind":    kind,
    }

    icon      = "📋" if kind == "playlist" else "📺"
    current_q = state.settings.get("quality", "best")
    q_label   = quality_label(current_q)

    await status_msg.edit(
        f"{icon} **{channel or kind.title()}**\n"
        f"{SEP}\n"
        f"⋄ Videos: `{len(items)}`\n"
        f"⋄ Quality: `{q_label}`\n"
        f"{SEP}\n"
        f"_Pick sort order & quality, then Start_",
        reply_markup=kb_sort(),
    )


# ---------------------------------------------------------------------------
# Callback query handler
# ---------------------------------------------------------------------------

@Client.on_callback_query(owner_filter)
async def on_callback(client: Client, cq: CallbackQuery):
    data    = cq.data
    chat_id = cq.message.chat.id

    # --- noop ---
    if data == "noop":
        await cq.answer()
        return

    # --- Sort ---
    if data.startswith("sort_"):
        order  = data.replace("sort_", "")
        cached = _scanned_items_cache.get(chat_id)
        if not cached:
            await cq.answer("Session expired. Resend the URL.", show_alert=True)
            return
        cached["items"] = sort_items(cached["items"], order)
        state.settings["sort_order"] = order
        state.mark_dirty()
        label = order.replace("_", " → ")
        await cq.answer(f"Sorted: {label}")
        try:
            await cq.message.edit_reply_markup(kb_sort())
        except Exception:
            pass

    # --- Quality menu ---
    elif data == "quality_menu":
        await cq.message.edit_reply_markup(kb_quality(state.settings.get("quality", "best")))

    elif data.startswith("quality_"):
        q = data.replace("quality_", "")
        if q == "back":
            # Go back to correct keyboard depending on cached kind
            cached = _scanned_items_cache.get(chat_id)
            kind   = (cached or {}).get("kind", "playlist")
            if kind == "video":
                await cq.message.edit_reply_markup(kb_video())
            else:
                await cq.message.edit_reply_markup(kb_sort())
            return
        state.settings["quality"] = q
        state.mark_dirty()
        await cq.answer(f"Quality: {quality_label(q)}")
        await cq.message.edit_reply_markup(kb_quality(q))

    # --- Actions ---
    elif data.startswith("action_"):
        action = data.replace("action_", "")

        if action == "start":
            cached = _scanned_items_cache.get(chat_id)
            if not cached:
                await cq.answer("Session expired. Resend the URL.", show_alert=True)
                return
            quality        = state.settings.get("quality", "best")
            added, skipped = state.add_tasks(cached["items"], source=cached["kind"], quality=quality)
            _scanned_items_cache.pop(chat_id, None)

            q_label = quality_label(quality)
            kind    = cached.get("kind", "video")
            icon    = "📹" if kind == "video" else ("📋" if kind == "playlist" else "📺")

            try:
                await cq.message.edit_reply_markup(kb_processing())
            except Exception:
                pass
            await cq.answer(f"{icon} {added} added  |  {skipped} skipped", show_alert=(added == 0))

        elif action == "pause":
            state.settings["paused"] = True
            state.mark_dirty()
            await cq.answer("⏸ Paused")

        elif action == "resume":
            state.settings["paused"] = False
            state.mark_dirty()
            await cq.answer("▶️ Resumed")

        elif action == "cancel":
            # Discard cached items (used when user taps Discard on scan result)
            _scanned_items_cache.pop(chat_id, None)
            removed = 0
            for t in list(state.all_tasks()):
                if t.status in (PENDING, "downloading", "downloaded", "uploading"):
                    trigger_cancel(t.id)
                    state.cancel_and_remove(t.id)
                    removed += 1
            if removed:
                await cq.answer(f"🚫 {removed} tasks removed", show_alert=True)
            else:
                await cq.answer("✕ Discarded")

        elif action == "status":
            c = state.counts()
            await cq.answer(
                f"✅{c['completed']} ❌{c['failed']} ⏳{c['pending']} ⬇{c['downloading']} 📤{c['uploading']}",
                show_alert=True,
            )

        elif action == "tasks":
            tasks    = state.all_tasks()
            active_t = [t for t in tasks if t.status in ("pending", "downloading", "downloaded", "uploading")]
            other_t  = [t for t in tasks if t.status not in ("pending", "downloading", "downloaded", "uploading")]
            ordered  = active_t + other_t
            if not ordered:
                await cq.answer("Queue is empty", show_alert=True)
                return
            text = (
                f"❖ **𝗧𝗮𝘀𝗸 𝗟𝗶𝘀𝘁**\n"
                f"{SEP}\n"
                f"⋄ Active: `{len(active_t)}`  |  Total: `{len(ordered)}`\n"
                f"_Tap ❌ to cancel_"
            )
            await cq.message.reply(text, reply_markup=kb_tasks_page(ordered, page=0))
            await cq.answer()

        elif action == "queue":
            tasks = state.all_tasks()
            text  = "\n".join(f"`{t.id[:8]}` {short(t.title, 28)} [{t.status}]" for t in tasks[:20])
            await cq.answer(text[:200] or "Empty queue", show_alert=True)

        elif action == "diskspace":
            await cq.answer(sys_disk_report()[:200], show_alert=True)

        elif action == "serverinfo":
            await cq.answer(sys_server_report()[:200], show_alert=True)

    # --- Per-task cancel ---
    elif data.startswith("cancel_task_"):
        vid   = data.replace("cancel_task_", "")
        task  = state.get(vid)
        title = short((task.title if task else None) or vid, 30)
        trigger_cancel(vid)
        removed = state.cancel_and_remove(vid)
        if removed:
            await cq.answer(f"🚫 Removed: {title}", show_alert=True)
        else:
            await cq.answer("Task not found", show_alert=True)

        tasks    = state.all_tasks()
        active_t = [t for t in tasks if t.status in ("pending", "downloading", "downloaded", "uploading")]
        other_t  = [t for t in tasks if t.status not in ("pending", "downloading", "downloaded", "uploading")]
        ordered  = active_t + other_t
        if ordered:
            try:
                await cq.message.edit_reply_markup(kb_tasks_page(ordered, page=0))
            except Exception:
                pass
        else:
            try:
                await cq.message.edit("_Queue is empty._")
            except Exception:
                pass

    # --- Task info ---
    elif data.startswith("task_info_"):
        vid  = data.replace("task_info_", "")
        task = state.get(vid)
        if task:
            dur = f" · {task.duration}" if task.duration and task.duration != "?" else ""
            err = f"\n⚠️ `{task.error[:100]}`" if task.error else ""
            await cq.answer(
                f"{short(task.title, 40)}{dur}\nStatus: {task.status}{err}",
                show_alert=True,
            )
        else:
            await cq.answer("Task not found", show_alert=True)

    # --- Tasks pagination ---
    elif data.startswith("tasks_page_"):
        page     = int(data.replace("tasks_page_", ""))
        tasks    = state.all_tasks()
        active_t = [t for t in tasks if t.status in ("pending", "downloading", "downloaded", "uploading")]
        other_t  = [t for t in tasks if t.status not in ("pending", "downloading", "downloaded", "uploading")]
        ordered  = active_t + other_t
        try:
            await cq.message.edit_reply_markup(kb_tasks_page(ordered, page=page))
        except Exception:
            pass
        await cq.answer()

    # --- Tasks close ---
    elif data == "tasks_close":
        try:
            await cq.message.delete()
        except Exception:
            pass
        await cq.answer()

    # --- Purge confirm ---
    elif data.startswith("purge_confirm_"):
        n = int(data.replace("purge_confirm_", ""))
        await cq.message.delete()

        status  = await client.send_message(chat_id, f"🗑 Deleting {n} messages…")
        msg_ids = []
        async for msg in client.get_chat_history(chat_id, limit=n + 5):
            msg_ids.append(msg.id)
        for i in range(0, len(msg_ids), 100):
            try:
                await client.delete_messages(chat_id, msg_ids[i:i + 100])
            except Exception:
                pass
        try:
            confirm = await client.send_message(chat_id, f"✅ Purged `{len(msg_ids)}` messages.")
            await asyncio.sleep(3)
            await confirm.delete()
        except Exception:
            pass
        await cq.answer()

    # --- Confirmations ---
    elif data.startswith("confirm_"):
        action = data.replace("confirm_", "")

        if action == "clear":
            removed = state.reset_finished()
            await cq.message.edit(f"✅ Cleared `{removed}` finished tasks.")
            await cq.answer()

        elif action == "resetqueue":
            removed = 0
            for t in list(state.all_tasks()):
                if t.status in (PENDING, "downloading", "downloaded", "uploading"):
                    trigger_cancel(t.id)
                    state.cancel_and_remove(t.id)
                    removed += 1
            await cq.message.edit(f"🚫 `{removed}` tasks removed from queue.")
            await cq.answer("Done!")

        elif action == "no":
            await cq.message.delete()
            await cq.answer()

    else:
        await cq.answer()
