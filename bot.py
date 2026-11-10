"""Render worker entry point for the Telegram media caption bot."""

import os
import html
import re
import threading

import telebot
from telebot import apihelper
from pymongo import MongoClient

import group_media_caption


def _env_admin_ids():
    raw = os.getenv("ADMIN_USER_IDS", "")
    try:
        return {int(value.strip()) for value in raw.split(",") if value.strip()}
    except ValueError as exc:
        raise RuntimeError("ADMIN_USER_IDS must be comma-separated Telegram user IDs") from exc


BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_USER_IDS = _env_admin_ids()
MONGODB_URI = os.getenv("MONGODB_URI", "").strip()
MONGODB_DATABASE = os.getenv("MONGODB_DATABASE", "caption_spoiler_bot").strip()
CONTACT = os.getenv("CONTACT", "@sxit4n").strip()
if not BOT_TOKEN:
    raise RuntimeError("Set TELEGRAM_BOT_TOKEN in the Render environment")
if not ADMIN_USER_IDS:
    raise RuntimeError("Set ADMIN_USER_IDS to at least one Telegram user ID")
if not MONGODB_URI:
    raise RuntimeError("Set MONGODB_URI in the Render environment")
if not MONGODB_DATABASE:
    raise RuntimeError("MONGODB_DATABASE cannot be empty")

mongo_client = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=10000)
settings_collection = mongo_client[MONGODB_DATABASE]["settings"]
mongo_client.admin.command("ping")
print(f"Connected to MongoDB database '{MONGODB_DATABASE}'", flush=True)
db_lock = threading.RLock()


def get_caption():
    with db_lock:
        setting = settings_collection.find_one({"_id": "media_caption"})
    if not setting:
        return ""
    caption = setting["value"]
    # Earlier builds HTML-escaped the admin's caption before saving it. Restore
    # recognized Telegram tags from those saved values so they render as rich
    # text instead of showing strings like &lt;b&gt; literally.
    tag_pattern = re.compile(
        r"&lt;(/?)(b|strong|i|em|u|ins|s|strike|del|code|pre|a|tg-spoiler|span)\b(.*?)&gt;",
        re.IGNORECASE | re.DOTALL,
    )

    def restore_tag(match):
        attributes = match.group(3).replace("&quot;", '"').replace("&#x27;", "'")
        return f"<{match.group(1)}{match.group(2)}{attributes}>"

    return tag_pattern.sub(restore_tag, caption)


def set_caption(caption):
    with db_lock:
        settings_collection.update_one(
            {"_id": "media_caption"},
            {"$set": {"value": caption}},
            upsert=True,
        )


def delete_caption():
    with db_lock:
        settings_collection.delete_one({"_id": "media_caption"})


def get_media_tag():
    with db_lock:
        setting = settings_collection.find_one({"_id": "media_tag"})
    if not setting:
        return ""
    return setting.get("value", "")


def set_media_tag(tag):
    with db_lock:
        settings_collection.update_one(
            {"_id": "media_tag"},
            {"$set": {"value": tag}},
            upsert=True,
        )


def delete_media_tag():
    with db_lock:
        settings_collection.delete_one({"_id": "media_tag"})


def get_protected_content(chat_id=None):
    if chat_id is not None:
        with db_lock:
            setting = settings_collection.find_one({"_id": f"protected_content:{chat_id}"})
        if setting:
            return bool(setting["value"])
    with db_lock:
        setting = settings_collection.find_one({"_id": "protected_content"})
    return bool(setting["value"]) if setting else True


def set_protected_content(enabled):
    with db_lock:
        settings_collection.update_one(
            {"_id": "protected_content"},
            {"$set": {"value": bool(enabled)}},
            upsert=True,
        )


def set_group_protected_content(chat_id, enabled):
    with db_lock:
        settings_collection.update_one(
            {"_id": f"protected_content:{chat_id}"},
            {"$set": {"chat_id": int(chat_id), "value": bool(enabled)}},
            upsert=True,
        )


def reset_group_protected_content(chat_id):
    with db_lock:
        settings_collection.delete_one({"_id": f"protected_content:{chat_id}"})


def has_group_protection_override(chat_id):
    with db_lock:
        return settings_collection.find_one({"_id": f"protected_content:{chat_id}"}, {"_id": 1}) is not None


bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")
# Keep the HTTP read timeout longer than Telegram's long-poll timeout. If they
# are equal, normal network jitter can turn an empty long poll into a timeout.
apihelper.READ_TIMEOUT = int(os.getenv("TELEGRAM_READ_TIMEOUT", "60"))
_private_reply_lock = threading.RLock()
_latest_private_reply = {}
_unwrapped_send_message = bot.send_message


def _tracked_send_message(chat_id, text, *args, **kwargs):
    try:
        is_private_chat = int(chat_id) > 0
    except (TypeError, ValueError):
        is_private_chat = False
    if is_private_chat:
        with _private_reply_lock:
            previous_id = _latest_private_reply.pop(int(chat_id), None)
        if previous_id is not None:
            try:
                bot.delete_message(int(chat_id), previous_id)
            except Exception as exc:
                print(f"[private-chat] couldn't remove previous bot reply chat={chat_id}: {exc}", flush=True)
    sent = _unwrapped_send_message(chat_id, text, *args, **kwargs)
    if is_private_chat and getattr(sent, "message_id", None) is not None:
        with _private_reply_lock:
            _latest_private_reply[int(chat_id)] = sent.message_id
    return sent


bot.send_message = _tracked_send_message


def clear_previous_private_reply(update):
    """Remove the latest bot DM when the user starts another interaction."""
    incoming = getattr(update, "message", None) or getattr(update, "edited_message", None)
    if incoming is None:
        callback = getattr(update, "callback_query", None)
        incoming = getattr(callback, "message", None) if callback else None
    chat = getattr(incoming, "chat", None)
    if not chat or getattr(chat, "type", None) != "private":
        return
    chat_id = chat.id
    with _private_reply_lock:
        previous_id = _latest_private_reply.pop(chat_id, None)
    if previous_id is not None:
        try:
            bot.delete_message(chat_id, previous_id)
        except Exception as exc:
            print(f"[private-chat] couldn't remove previous bot reply chat={chat_id}: {exc}", flush=True)


def _is_configured_admin(message):
    return bool(message.from_user and message.from_user.id in ADMIN_USER_IDS)


def _admin_private(message):
    return message.chat.type == "private" and _is_configured_admin(message)


def _main_menu():
    markup = telebot.types.InlineKeyboardMarkup()
    markup.row(
        telebot.types.InlineKeyboardButton("✍️ Set cap", callback_data="caption:set"),
        telebot.types.InlineKeyboardButton("🗑 Delete cap", callback_data="caption:delete"),
    )
    markup.row(
        telebot.types.InlineKeyboardButton("🏷 Set top tag", callback_data="tag:set"),
        telebot.types.InlineKeyboardButton("🗑 Delete tag", callback_data="tag:delete"),
    )
    return markup


def _cancel_menu():
    markup = telebot.types.InlineKeyboardMarkup()
    markup.add(telebot.types.InlineKeyboardButton("Cancel", callback_data="caption:cancel"))
    return markup


def _caption_markup(text, entities=None):
    # Prefer Telegram's formatting entities, and also accept explicitly typed
    # Telegram HTML tags in the caption text.
    if re.search(r"</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|a|tg-spoiler|span)\b", text or "", re.IGNORECASE):
        return text
    return telebot.formatting.apply_html_entities(text or "", entities or None)


@bot.message_handler(commands=["start", "help"], func=_admin_private)
def admin_help(message):
    bot.send_message(
        message.chat.id,
        "yo, caption bot is locked in 🎬\n\n"
        "I add your saved caption to group and channel admin media.\n"
        "Set or delete the caption, and set or delete a separate top tag shown above reposted media. Protected content starts ON.\n"
        "In a group, admins can use /protection on, /protection off, or /protection reset.",
        reply_markup=_main_menu(),
    )


@bot.callback_query_handler(func=lambda call: call.data in ("caption:set", "caption:delete", "tag:set", "tag:delete", "caption:cancel"))
def handle_caption_button(call):
    user = getattr(call, "from_user", None)
    message = getattr(call, "message", None)
    if (
        not user
        or user.id not in ADMIN_USER_IDS
        or not message
        or not message.chat
        or message.chat.type != "private"
    ):
        bot.answer_callback_query(call.id, "Not authorized")
        if user:
            bot.send_message(user.id, f"🚫 Not authorized. Contact the admin: {html.escape(CONTACT)}")
        return

    if call.data == "caption:set":
        bot.set_state(user.id, "awaiting_media_caption", message.chat.id)
        current = get_caption() or "<i>No caption is set yet.</i>"
        bot.answer_callback_query(call.id)
        bot.send_message(
            message.chat.id,
            "Current caption:\n\n" + current + "\n\nSend the new caption as text. Telegram HTML tags are supported.",
            reply_markup=_cancel_menu(),
        )
    elif call.data == "tag:set":
        bot.set_state(user.id, "awaiting_media_tag", message.chat.id)
        current = get_media_tag() or "<i>No top tag is set yet.</i>"
        bot.answer_callback_query(call.id)
        bot.send_message(
            message.chat.id,
            "Current top tag:\n\n" + current + "\n\nSend the tag text. It will be posted as a separate message above each reposted media item. HTML tags are supported.",
            reply_markup=_cancel_menu(),
        )
    elif call.data == "tag:delete":
        delete_media_tag()
        bot.delete_state(user.id, message.chat.id)
        bot.answer_callback_query(call.id, "Top tag deleted")
        bot.send_message(message.chat.id, "Top tag deleted 🧹", reply_markup=_main_menu())
    elif call.data == "caption:delete":
        delete_caption()
        bot.delete_state(user.id, message.chat.id)
        bot.answer_callback_query(call.id, "Caption deleted")
        bot.send_message(message.chat.id, "Caption deleted 🧹", reply_markup=_main_menu())
    else:
        bot.delete_state(user.id, message.chat.id)
        bot.answer_callback_query(call.id, "Cancelled")
        bot.send_message(message.chat.id, "All good, cancelled.", reply_markup=_main_menu())


@bot.message_handler(commands=["setmediacaption", "setcap"], func=_admin_private)
def begin_caption_update(message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1:
        text = parts[1].strip()
        if text:
            if len(text) > 1024:
                bot.reply_to(message, "That caption exceeds Telegram's 1024 character media caption limit.")
                return
            set_caption(_caption_markup(text))
            bot.reply_to(message, "Saved. New eligible group media will use this caption.")
            return
    current = get_caption() or "<i>No caption is set yet.</i>"
    bot.set_state(message.from_user.id, "awaiting_media_caption", message.chat.id)
    bot.send_message(
        message.chat.id,
        "Current caption:\n\n" + current + "\n\nSend the new caption, or cancel.",
        reply_markup=_cancel_menu(),
    )


@bot.message_handler(commands=["getmediacaption"], func=_admin_private)
def show_caption(message):
    caption = get_caption()
    bot.reply_to(message, caption or "No media caption is set.", reply_markup=_main_menu())


@bot.message_handler(commands=["deletecap"], func=_admin_private)
def delete_caption_command(message):
    delete_caption()
    bot.reply_to(message, "Caption deleted 🧹", reply_markup=_main_menu())


@bot.message_handler(commands=["settag"], func=_admin_private)
def begin_media_tag_update(message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1 and parts[1].strip():
        tag = parts[1].strip()
        if len(tag) > 4096:
            bot.reply_to(message, "That tag exceeds Telegram's 4096 character message limit.")
            return
        set_media_tag(_caption_markup(tag))
        bot.reply_to(message, "Top tag saved. It will appear in a separate message above new reposted media.", reply_markup=_main_menu())
        return
    current = get_media_tag() or "<i>No top tag is set yet.</i>"
    bot.set_state(message.from_user.id, "awaiting_media_tag", message.chat.id)
    bot.send_message(
        message.chat.id,
        "Current top tag:\n\n" + current + "\n\nSend the tag text, or cancel. It will be posted above each media repost. HTML tags are supported.",
        reply_markup=_cancel_menu(),
    )


@bot.message_handler(commands=["deletetag"], func=_admin_private)
def delete_media_tag_command(message):
    delete_media_tag()
    bot.reply_to(message, "Top tag deleted 🧹", reply_markup=_main_menu())


@bot.message_handler(commands=["cancel"], func=_admin_private)
def cancel_caption_update(message):
    bot.delete_state(message.from_user.id, message.chat.id)
    bot.reply_to(message, "Cancelled.", reply_markup=_main_menu())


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
    if len(message.text) > 1024:
        bot.reply_to(message, "That caption exceeds Telegram's 1024 character media caption limit. Send a shorter caption.")
        return
    caption_html = _caption_markup(message.text, message.entities)
    set_caption(caption_html)
    bot.delete_state(message.from_user.id, message.chat.id)
    bot.reply_to(message, "Saved. New eligible group media will use this caption.", reply_markup=_main_menu())


@bot.message_handler(
    content_types=["text", "photo", "video", "document", "audio", "animation", "voice"],
    func=lambda message: _admin_private(message) and bot.get_state(message.from_user.id, message.chat.id) == "awaiting_media_tag",
)
def save_next_message_as_tag(message):
    if message.text and message.text.startswith("/"):
        return
    if message.content_type != "text" or not (message.text or "").strip():
        bot.reply_to(message, "Please send the tag as text, or use /cancel.")
        return
    tag = message.text.strip()
    if len(tag) > 4096:
        bot.reply_to(message, "That tag exceeds Telegram's 4096 character message limit. Send a shorter tag.")
        return
    set_media_tag(_caption_markup(tag, message.entities))
    bot.delete_state(message.from_user.id, message.chat.id)
    bot.reply_to(message, "Top tag saved. It will appear above new reposted media.", reply_markup=_main_menu())


@bot.message_handler(
    content_types=["text", "photo", "video", "document", "audio", "animation", "voice", "sticker", "video_note"],
    func=lambda message: message.chat.type == "private" and not _is_configured_admin(message),
)
def reject_unauthorized_private_access(message):
    bot.reply_to(message, f"🚫 Not authorized. Contact the admin: {html.escape(CONTACT)}")


def _reply_group_protection(message, text, vanish=False):
    response = bot.reply_to(message, text)
    if vanish:
        for target_id in (getattr(message, "message_id", None), getattr(response, "message_id", None)):
            if target_id is None:
                continue
            timer = threading.Timer(7, _delete_group_message, args=(message.chat.id, target_id))
            timer.daemon = True
            timer.start()
    return response


def _delete_group_message(chat_id, message_id):
    try:
        bot.delete_message(chat_id, message_id)
    except Exception as exc:
        print(f"[group-protection] couldn't delete temporary message chat={chat_id} message={message_id}: {exc}", flush=True)


@bot.message_handler(
    commands=["protection", "protection_on", "protection_off"],
    func=lambda message: bool(message.chat and message.chat.type in ("group", "supergroup")),
)
def configure_group_protection(message):
    if not group_media_caption._is_group_admin_media_sender(message):
        _reply_group_protection(message, "Only a group admin can change this group's protection setting.")
        return

    parts = (message.text or "").split(maxsplit=1)
    command = parts[0].split("@", 1)[0].lstrip("/").lower() if parts else "protection"
    if command == "protection_on":
        action = "on"
    elif command == "protection_off":
        action = "off"
    else:
        action = parts[1].strip().lower() if len(parts) > 1 else ""
    chat_id = message.chat.id
    if action in ("on", "off"):
        enabled = action == "on"
        set_group_protected_content(chat_id, enabled)
        status = "ON 🔒" if enabled else "OFF 🔓"
        _reply_group_protection(
            message,
            f"Protected content for this group is now {status}. This applies to new reposts only; existing posts keep their original setting.",
            vanish=True,
        )
        return
    if action == "reset":
        reset_group_protected_content(chat_id)
        status = "ON 🔒" if get_protected_content(chat_id) else "OFF 🔓"
        _reply_group_protection(message, f"This group now follows the default setting: protected content {status}.")
        return
    if action:
        _reply_group_protection(message, "Use /protection_on, /protection_off, or /protection reset.")
        return

    enabled = get_protected_content(chat_id)
    source = "group-specific setting" if has_group_protection_override(chat_id) else "global default"
    status = "ON 🔒" if enabled else "OFF 🔓"
    _reply_group_protection(
        message,
        f"Protected content for this group: {status} ({source}).\n"
        "Use /protection_on or /protection_off to change it, or /protection reset to use the global default.",
    )


def configure_command_menus():
    private_commands = [
        telebot.types.BotCommand("start", "Open the caption bot menu"),
        telebot.types.BotCommand("setcap", "Set the media caption"),
        telebot.types.BotCommand("deletecap", "Delete the saved caption"),
        telebot.types.BotCommand("settag", "Set the top media tag"),
        telebot.types.BotCommand("deletetag", "Delete the top media tag"),
    ]
    group_commands = [
        telebot.types.BotCommand("protection_on", "Protect new reposts in this group"),
        telebot.types.BotCommand("protection_off", "Allow forwarding of new reposts in this group"),
    ]
    bot.set_my_commands(private_commands, scope=telebot.types.BotCommandScopeAllPrivateChats())
    bot.set_my_commands(group_commands, scope=telebot.types.BotCommandScopeAllGroupChats())


def _schedule_delete(chat_id, message_id, delay):
    # Replacement media is intentionally kept. The handler's notification
    # messages are not scheduled for deletion in this standalone deployment.
    return None


group_media_caption.configure(
    bot_client=bot,
    anonymous_bot_id=int(os.getenv("GROUP_ANONYMOUS_BOT_ID", "1087968824")),
    get_caption=get_caption,
    get_tag=get_media_tag,
    schedule_delete=_schedule_delete,
    get_protected_content=get_protected_content,
)
group_media_caption.register_handlers()


if __name__ == "__main__":
    raise SystemExit("Start this app with 'python web.py' so Telegram can deliver updates by webhook.")
