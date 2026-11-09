"""Render worker entry point for the Telegram media caption bot."""

import os
import html
import sqlite3
import threading
import time
from pathlib import Path

import telebot

import group_media_caption


def _env_admin_ids():
    raw = os.getenv("ADMIN_USER_IDS", "")
    try:
        return {int(value.strip()) for value in raw.split(",") if value.strip()}
    except ValueError as exc:
        raise RuntimeError("ADMIN_USER_IDS must be comma-separated Telegram user IDs") from exc


BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_USER_IDS = _env_admin_ids()
DB_PATH = Path(os.getenv("DATA_FILE", "/var/data/bot_data.sqlite3"))
if not BOT_TOKEN:
    raise RuntimeError("Set TELEGRAM_BOT_TOKEN in the Render environment")
if not ADMIN_USER_IDS:
    raise RuntimeError("Set ADMIN_USER_IDS to at least one Telegram user ID")

try:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Confirm the directory is writable before opening SQLite. On Render, a
    # persistent disk is only writable when it is attached to the service.
    probe_path = DB_PATH.parent / ".write_check"
    probe_path.touch(exist_ok=True)
    probe_path.unlink(missing_ok=True)
except OSError as exc:
    fallback_path = Path(__file__).resolve().parent / "bot_data.sqlite3"
    print(
        f"WARNING: cannot write DATA_FILE directory {DB_PATH.parent} ({exc}); "
        f"using {fallback_path}. Caption changes may be lost when this service restarts. "
        "Attach a writable Render disk mounted at /var/data to keep them.",
        flush=True,
    )
    DB_PATH = fallback_path
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
db_lock = threading.RLock()


def _connect():
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.execute("PRAGMA journal_mode=WAL")
    return connection


with _connect() as connection:
    connection.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    initial_caption = os.getenv("INITIAL_MEDIA_CAPTION", "").strip()
    if initial_caption:
        connection.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('media_caption', ?)",
            (initial_caption,),
        )


def get_caption():
    with db_lock, _connect() as connection:
        row = connection.execute("SELECT value FROM settings WHERE key='media_caption'").fetchone()
    return row[0] if row else ""


def set_caption(caption):
    with db_lock, _connect() as connection:
        connection.execute(
            "INSERT INTO settings (key, value) VALUES ('media_caption', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (caption,),
        )


bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")


def _is_configured_admin(message):
    return bool(message.from_user and message.from_user.id in ADMIN_USER_IDS)


def _admin_private(message):
    return message.chat.type == "private" and _is_configured_admin(message)


@bot.message_handler(commands=["start", "help"], func=_admin_private)
def admin_help(message):
    bot.reply_to(
        message,
        "I add the saved caption to media posted by group admins.\n\n"
        "Send /setmediacaption followed by the caption, or send /setmediacaption "
        "alone and then send the caption in your next private message.\n"
        "Use /getmediacaption to view it and /cancel to cancel a pending update.",
    )


@bot.message_handler(commands=["setmediacaption"], func=_admin_private)
def begin_caption_update(message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1:
        text = parts[1].strip()
        if text:
            if len(text) > 1024:
                bot.reply_to(message, "That caption exceeds Telegram's 1024 character media caption limit.")
                return
            # Arguments after a slash command have shifted entity offsets, so
            # store them as plain text safely instead of reusing those offsets.
            set_caption(html.escape(text))
            bot.reply_to(message, "Saved. New eligible group media will use this caption.")
            return
    bot.set_state(message.from_user.id, "awaiting_media_caption", message.chat.id)
    bot.reply_to(message, "Send the caption you want me to add in your next message. Use /cancel to stop.")


@bot.message_handler(commands=["getmediacaption"], func=_admin_private)
def show_caption(message):
    caption = get_caption()
    bot.reply_to(message, caption or "No media caption is set.")


@bot.message_handler(commands=["cancel"], func=_admin_private)
def cancel_caption_update(message):
    bot.delete_state(message.from_user.id, message.chat.id)
    bot.reply_to(message, "Cancelled.")


@bot.message_handler(
    content_types=["text", "photo", "video", "document", "audio", "animation", "voice"],
    func=lambda message: _admin_private(message) and bot.get_state(message.from_user.id, message.chat.id) == "awaiting_media_caption",
)
def save_next_message_as_caption(message):
    if message.text and message.text.startswith("/"):
        return
    if message.content_type != "text" or not (message.text or "").strip():
        bot.reply_to(message, "Please send the caption as text, or use /cancel.")
        return
    caption_html = telebot.formatting.apply_html_entities(message.text, message.entities)
    if len(message.text) > 1024:
        bot.reply_to(message, "That caption exceeds Telegram's 1024 character media caption limit. Send a shorter caption.")
        return
    set_caption(caption_html)
    bot.delete_state(message.from_user.id, message.chat.id)
    bot.reply_to(message, "Saved. New eligible group media will use this caption.")


@bot.message_handler(commands=["setmediacaption", "getmediacaption", "cancel"], func=lambda message: message.chat.type == "private")
def reject_unconfigured_admin(message):
    bot.reply_to(message, "You are not allowed to configure this bot.")


def _schedule_delete(chat_id, message_id, delay):
    # Replacement media is intentionally kept. The handler's notification
    # messages are not scheduled for deletion in this standalone deployment.
    return None


group_media_caption.configure(
    bot_client=bot,
    anonymous_bot_id=int(os.getenv("GROUP_ANONYMOUS_BOT_ID", "1087968824")),
    get_caption=get_caption,
    schedule_delete=_schedule_delete,
)
group_media_caption.register_handlers()


if __name__ == "__main__":
    print("Telegram caption bot starting", flush=True)
    bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=25)
