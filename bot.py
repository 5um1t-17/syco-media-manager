"""Render worker entry point for the Telegram media caption bot."""

import os
import html
import re
import secrets
import threading

import telebot
from telebot import apihelper
from pymongo import MongoClient

import group_media_caption
from caption_links import link_button, split_caption_links, telegram_caption_html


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
_caption_preview_pending = {}
_caption_preview_lock = threading.RLock()


# In-memory caches to eliminate redundant remote DB lookups during high-volume bulk media bursts
_caption_cache = {"value": None}
_protection_cache = {}
_spoiler_cache = {}
_rich_caption_mode_cache = {}
_caption_append_cache = {}


def get_caption():
    with db_lock:
        if _caption_cache["value"] is not None:
            return _caption_cache["value"]
        try:
            setting = settings_collection.find_one({"_id": "media_caption"})
        except Exception as exc:
            print(f"[db] error reading media_caption from MongoDB: {exc}", flush=True)
            return _caption_cache.get("value") or ""

    if not setting:
        with db_lock:
            _caption_cache["value"] = ""
        return ""
    caption = setting.get("value", "")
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

    formatted_caption = tag_pattern.sub(restore_tag, caption)
    with db_lock:
        _caption_cache["value"] = formatted_caption
    return formatted_caption


def set_caption(caption):
    with db_lock:
        _caption_cache["value"] = caption
        try:
            settings_collection.update_one(
                {"_id": "media_caption"},
                {"$set": {"value": caption}},
                upsert=True,
            )
        except Exception as exc:
            print(f"[db] error saving media_caption to MongoDB: {exc}", flush=True)
            raise


def delete_caption():
    with db_lock:
        _caption_cache["value"] = ""
        try:
            settings_collection.delete_one({"_id": "media_caption"})
        except Exception as exc:
            print(f"[db] error deleting media_caption from MongoDB: {exc}", flush=True)
            raise


def get_album_link_message(chat_id, media_group_id):
    """Find an album's button reply and links, including after a restart."""
    key = f"album_link_reply:{chat_id}:{media_group_id}"
    try:
        setting = settings_collection.find_one({"_id": key})
        return setting
    except Exception as exc:
        print(f"[db] error reading album link reply: {exc}", flush=True)
        return None


def set_album_link_message(chat_id, media_group_id, message_id, links=()):
    key = f"album_link_reply:{chat_id}:{media_group_id}"
    try:
        if message_id is None:
            settings_collection.delete_one({"_id": key})
        else:
            settings_collection.update_one(
                {"_id": key}, {"$set": {"message_id": message_id, "links": list(links)}}, upsert=True,
            )
    except Exception as exc:
        print(f"[db] error saving album link reply: {exc}", flush=True)


def get_caption_button_style(chat_id):
    """Read the previous alternating button style so it survives restarts."""
    try:
        setting = settings_collection.find_one({"_id": f"caption_button_style:{chat_id}"})
        style = setting.get("value") if setting else None
        return style if style in ("success", "danger") else None
    except Exception as exc:
        print(f"[db] error reading caption button style for {chat_id}: {exc}", flush=True)
        return None


def set_caption_button_style(chat_id, style):
    if style not in ("success", "danger"):
        return
    try:
        settings_collection.update_one(
            {"_id": f"caption_button_style:{chat_id}"},
            {"$set": {"value": style}},
            upsert=True,
        )
    except Exception as exc:
        print(f"[db] error saving caption button style for {chat_id}: {exc}", flush=True)


def get_protected_content(chat_id=None):
    if chat_id is not None:
        with db_lock:
            if chat_id in _protection_cache:
                return _protection_cache[chat_id]
            try:
                setting = settings_collection.find_one({"_id": f"protected_content:{chat_id}"})
                if setting:
                    val = bool(setting.get("value", True))
                    _protection_cache[chat_id] = val
                    return val
            except Exception as exc:
                print(f"[db] error reading group protection for {chat_id}: {exc}", flush=True)
                return True

    with db_lock:
        if "global" in _protection_cache:
            return _protection_cache["global"]
        try:
            setting = settings_collection.find_one({"_id": "protected_content"})
            val = bool(setting["value"]) if setting else True
            _protection_cache["global"] = val
            return val
        except Exception as exc:
            print(f"[db] error reading global protection: {exc}", flush=True)
            return True


def set_protected_content(enabled):
    with db_lock:
        _protection_cache["global"] = bool(enabled)
        try:
            settings_collection.update_one(
                {"_id": "protected_content"},
                {"$set": {"value": bool(enabled)}},
                upsert=True,
            )
        except Exception as exc:
            print(f"[db] error updating global protection: {exc}", flush=True)
            raise


def set_group_protected_content(chat_id, enabled):
    with db_lock:
        _protection_cache[chat_id] = bool(enabled)
        try:
            settings_collection.update_one(
                {"_id": f"protected_content:{chat_id}"},
                {"$set": {"chat_id": int(chat_id), "value": bool(enabled)}},
                upsert=True,
            )
        except Exception as exc:
            print(f"[db] error updating group protection for {chat_id}: {exc}", flush=True)
            raise


def reset_group_protected_content(chat_id):
    with db_lock:
        _protection_cache.pop(chat_id, None)
        try:
            settings_collection.delete_one({"_id": f"protected_content:{chat_id}"})
        except Exception as exc:
            print(f"[db] error resetting group protection for {chat_id}: {exc}", flush=True)
            raise


def has_group_protection_override(chat_id):
    with db_lock:
        try:
            return settings_collection.find_one({"_id": f"protected_content:{chat_id}"}, {"_id": 1}) is not None
        except Exception as exc:
            print(f"[db] error checking group protection override: {exc}", flush=True)
            return False


def get_group_rich_caption_mode(chat_id):
    """Rich captions are enabled by default and can be overridden per group."""
    with db_lock:
        if chat_id in _rich_caption_mode_cache:
            return _rich_caption_mode_cache[chat_id]
        try:
            setting = settings_collection.find_one({"_id": f"rich_caption_mode:{chat_id}"})
            enabled = bool(setting.get("value", True)) if setting else True
            _rich_caption_mode_cache[chat_id] = enabled
            return enabled
        except Exception as exc:
            print(f"[db] error reading rich caption mode for {chat_id}: {exc}", flush=True)
            return True


def set_group_rich_caption_mode(chat_id, enabled):
    with db_lock:
        _rich_caption_mode_cache[chat_id] = bool(enabled)
        try:
            settings_collection.update_one(
                {"_id": f"rich_caption_mode:{chat_id}"},
                {"$set": {"chat_id": int(chat_id), "value": bool(enabled)}},
                upsert=True,
            )
        except Exception as exc:
            print(f"[db] error updating rich caption mode for {chat_id}: {exc}", flush=True)
            raise


def get_group_caption_append_enabled(chat_id):
    """Saved captions are appended by default and can be disabled per group."""
    with db_lock:
        if chat_id in _caption_append_cache:
            return _caption_append_cache[chat_id]
        try:
            setting = settings_collection.find_one({"_id": f"caption_append:{chat_id}"})
            enabled = bool(setting.get("value", True)) if setting else True
            _caption_append_cache[chat_id] = enabled
            return enabled
        except Exception as exc:
            print(f"[db] error reading caption append setting for {chat_id}: {exc}", flush=True)
            return True


def set_group_caption_append_enabled(chat_id, enabled):
    with db_lock:
        _caption_append_cache[chat_id] = bool(enabled)
        try:
            settings_collection.update_one(
                {"_id": f"caption_append:{chat_id}"},
                {"$set": {"chat_id": int(chat_id), "value": bool(enabled)}},
                upsert=True,
            )
        except Exception as exc:
            print(f"[db] error updating caption append setting for {chat_id}: {exc}", flush=True)
            raise


def get_spoiler_effect(chat_id=None):
    if chat_id is not None:
        with db_lock:
            if chat_id in _spoiler_cache:
                return _spoiler_cache[chat_id]
            try:
                setting = settings_collection.find_one({"_id": f"spoiler_effect:{chat_id}"})
                if setting:
                    val = bool(setting.get("value", True))
                    _spoiler_cache[chat_id] = val
                    return val
            except Exception as exc:
                print(f"[db] error reading group spoiler setting for {chat_id}: {exc}", flush=True)
                return True

    with db_lock:
        if "global" in _spoiler_cache:
            return _spoiler_cache["global"]
        try:
            setting = settings_collection.find_one({"_id": "spoiler_effect"})
            val = bool(setting["value"]) if setting else True
            _spoiler_cache["global"] = val
            return val
        except Exception as exc:
            print(f"[db] error reading global spoiler setting: {exc}", flush=True)
            return True


def set_group_spoiler_effect(chat_id, enabled):
    with db_lock:
        _spoiler_cache[chat_id] = bool(enabled)
        try:
            settings_collection.update_one(
                {"_id": f"spoiler_effect:{chat_id}"},
                {"$set": {"chat_id": int(chat_id), "value": bool(enabled)}},
                upsert=True,
            )
        except Exception as exc:
            print(f"[db] error updating group spoiler setting for {chat_id}: {exc}", flush=True)
            raise


def reset_group_spoiler_effect(chat_id):
    with db_lock:
        _spoiler_cache.pop(chat_id, None)
        try:
            settings_collection.delete_one({"_id": f"spoiler_effect:{chat_id}"})
        except Exception as exc:
            print(f"[db] error resetting group spoiler setting for {chat_id}: {exc}", flush=True)
            raise


def has_group_spoiler_override(chat_id):
    with db_lock:
        try:
            return settings_collection.find_one({"_id": f"spoiler_effect:{chat_id}"}, {"_id": 1}) is not None
        except Exception as exc:
            print(f"[db] error checking group spoiler override: {exc}", flush=True)
            return False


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
    return markup


def _cancel_menu():
    markup = telebot.types.InlineKeyboardMarkup()
    markup.add(telebot.types.InlineKeyboardButton("Cancel", callback_data="caption:cancel"))
    return markup


def _caption_preview_menu(token, links=()):
    markup = telebot.types.InlineKeyboardMarkup()
    for link in links:
        markup.row(link_button(link))
    markup.row(
        telebot.types.InlineKeyboardButton("✅ Save caption", callback_data=f"caption:confirm:{token}"),
        telebot.types.InlineKeyboardButton("Cancel", callback_data=f"caption:discard:{token}"),
    )
    return markup


def _show_caption_preview(user_id, chat_id, caption_html):
    token = secrets.token_hex(6)
    key = (user_id, chat_id, token)
    with _caption_preview_lock:
        for old_key in [item for item in _caption_preview_pending if item[:2] == (user_id, chat_id)]:
            _caption_preview_pending.pop(old_key, None)
        _caption_preview_pending[key] = caption_html
    bot.delete_state(user_id, chat_id)
    display_caption, links = split_caption_links(caption_html)
    preview_text = (
        "<b>Caption preview</b>\n\n"
        + (display_caption or "<i>Link buttons only</i>")
        + "\n\n<i>This formatted caption will be appended after existing media captions. Save it?</i>"
    )
    try:
        bot.send_message(
            chat_id,
            preview_text,
            parse_mode="HTML",
            reply_markup=_caption_preview_menu(token, links),
        )
    except Exception as error:
        with _caption_preview_lock:
            _caption_preview_pending.pop(key, None)
        print(f"[caption] preview could not be rendered for admin={user_id}: {error}", flush=True)
        bot.send_message(chat_id, "I couldn't render that preview. Check the HTML tags and send the caption again.", reply_markup=_main_menu())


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
        "Reply to one of my media posts with /cc to set or replace its custom caption.\n"
        "Group admins can reply to a message with /rs to send a forwardable copy after confirmation.\n"
        "Tap <b>Set cap</b> to update the saved media caption or <b>Delete cap</b> to clear it. Protected content starts ON.\n"
        "In a group, admins can use:\n"
        "• /cp on or /cp off to add or skip the saved caption for that group\n"
        "• /rich on or /rich off to choose rich or standard captions for that group\n"
        "• /protection on, /protection off, or /protection reset\n"
        "• /sp on (/sp_on), /sp off (/sp_off), or /sp reset",
        reply_markup=_main_menu(),
    )


@bot.callback_query_handler(func=lambda call: call.data in ("caption:set", "caption:delete", "caption:cancel") or (isinstance(call.data, str) and call.data.startswith(("caption:confirm:", "caption:discard:"))))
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

    if call.data.startswith(("caption:confirm:", "caption:discard:")):
        action, token = call.data.split(":", 2)[1:]
        key = (user.id, message.chat.id, token)
        with _caption_preview_lock:
            pending_caption = _caption_preview_pending.pop(key, None)
        if pending_caption is None:
            bot.answer_callback_query(call.id, "That preview expired")
            return
        if action == "confirm":
            try:
                set_caption(pending_caption)
            except Exception as error:
                print(f"[caption] couldn't save preview for admin={user.id}: {error}", flush=True)
                bot.answer_callback_query(call.id, "Save failed")
                bot.edit_message_text(
                    "I couldn't save the caption. Please try again.",
                    chat_id=message.chat.id,
                    message_id=message.message_id,
                    reply_markup=_main_menu(),
                )
                return
            bot.answer_callback_query(call.id, "Caption saved")
            bot.edit_message_text(
                "✅ Caption saved. New eligible media will use it.",
                chat_id=message.chat.id,
                message_id=message.message_id,
                reply_markup=_main_menu(),
            )
        else:
            bot.answer_callback_query(call.id, "Cancelled")
            bot.edit_message_text(
                "Caption update cancelled.",
                chat_id=message.chat.id,
                message_id=message.message_id,
                reply_markup=_main_menu(),
            )
        return

    if call.data == "caption:set":
        bot.set_state(user.id, "awaiting_media_caption", message.chat.id)
        current = telegram_caption_html(get_caption()) or "<i>No caption is set yet.</i>"
        bot.answer_callback_query(call.id)
        bot.send_message(
            message.chat.id,
            "Current caption:\n\n" + current + "\n\nSend the new caption as text. Telegram HTML tags are supported.",
            parse_mode="HTML",
            reply_markup=_cancel_menu(),
        )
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
            _show_caption_preview(message.from_user.id, message.chat.id, _caption_markup(text))
            return
    current = telegram_caption_html(get_caption()) or "<i>No caption is set yet.</i>"
    bot.set_state(message.from_user.id, "awaiting_media_caption", message.chat.id)
    bot.send_message(
        message.chat.id,
        "Current caption:\n\n" + current + "\n\nSend the new caption, or cancel.",
        parse_mode="HTML",
        reply_markup=_cancel_menu(),
    )


@bot.message_handler(commands=["getmediacaption"], func=_admin_private)
def show_caption(message):
    caption = telegram_caption_html(get_caption())
    bot.reply_to(message, caption or "No media caption is set.", reply_markup=_main_menu())


@bot.message_handler(commands=["deletecap"], func=_admin_private)
def delete_caption_command(message):
    delete_caption()
    bot.reply_to(message, "Caption deleted 🧹", reply_markup=_main_menu())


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
    _show_caption_preview(message.from_user.id, message.chat.id, caption_html)


@bot.message_handler(
    content_types=["text", "photo", "video", "document", "audio", "animation", "voice", "sticker", "video_note"],
    func=lambda message: message.chat.type == "private" and not _is_configured_admin(message),
)
def reject_unauthorized_private_access(message):
    bot.reply_to(message, f"🚫 Not authorized. Contact the admin: {html.escape(CONTACT)}")


def _reply_group_protection(message, text, vanish=True):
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
    if not message_id:
        return
    try:
        bot.delete_message(chat_id, message_id)
    except Exception as exc:
        err_msg = str(exc).lower()
        if "message to delete not found" in err_msg or "message can't be deleted" in err_msg:
            return
        print(f"[group-command] couldn't delete temporary message chat={chat_id} message={message_id}: {exc}", flush=True)


@bot.message_handler(
    commands=["protection", "protection_on", "protection_off"],
    func=lambda message: bool(message.chat and message.chat.type in ("group", "supergroup")),
)
def configure_group_protection(message):
    if not group_media_caption._is_group_admin_media_sender(message):
        _reply_group_protection(message, "Only a group admin can change this group's protection setting.", vanish=True)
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
        _reply_group_protection(message, f"This group now follows the default setting: protected content {status}.", vanish=True)
        return
    if action:
        _reply_group_protection(message, "Use /protection_on, /protection_off, or /protection reset.", vanish=True)
        return

    enabled = get_protected_content(chat_id)
    source = "group-specific setting" if has_group_protection_override(chat_id) else "global default"
    status = "ON 🔒" if enabled else "OFF 🔓"
    _reply_group_protection(
        message,
        f"Protected content for this group: {status} ({source}).\n"
        "Use /protection_on or /protection_off to change it, or /protection reset to use the global default.",
        vanish=True,
    )


@bot.message_handler(
    commands=["rich"],
    func=lambda message: bool(message.chat and message.chat.type in ("group", "supergroup")),
)
def configure_group_rich_caption_mode(message):
    if not group_media_caption._is_group_admin_media_sender(message):
        _reply_group_protection(message, "Only a group admin can change this group's caption mode.", vanish=True)
        return

    parts = (message.text or "").split(maxsplit=1)
    action = parts[1].strip().lower() if len(parts) > 1 else ""
    chat_id = message.chat.id
    if action in ("on", "off"):
        enabled = action == "on"
        try:
            set_group_rich_caption_mode(chat_id, enabled)
        except Exception:
            _reply_group_protection(message, "I couldn't save this group's caption mode. Please try again.", vanish=True)
            return
        mode = "Rich Messages" if enabled else "standard Telegram captions"
        _reply_group_protection(
            message,
            f"Caption mode for this group is now <b>{mode}</b>. This applies to new media reposts.",
            vanish=True,
        )
        return
    if action:
        _reply_group_protection(message, "Use /rich on for Rich Messages or /rich off for standard captions.", vanish=True)
        return

    enabled = get_group_rich_caption_mode(chat_id)
    mode = "Rich Messages" if enabled else "standard Telegram captions"
    _reply_group_protection(
        message,
        f"Caption mode for this group is <b>{mode}</b>.\n"
        "Use /rich on or /rich off to change it.",
        vanish=True,
    )


@bot.message_handler(
    commands=["cp"],
    func=lambda message: bool(message.chat and message.chat.type in ("group", "supergroup")),
)
def configure_group_caption_append(message):
    if not group_media_caption._is_group_admin_media_sender(message):
        _reply_group_protection(message, "Only a group admin can change caption addition for this group.", vanish=True)
        return

    parts = (message.text or "").split(maxsplit=1)
    action = parts[1].strip().lower() if len(parts) > 1 else ""
    chat_id = message.chat.id
    if action in ("on", "off"):
        enabled = action == "on"
        try:
            set_group_caption_append_enabled(chat_id, enabled)
        except Exception:
            _reply_group_protection(message, "I couldn't save this group's caption setting. Please try again.", vanish=True)
            return
        status = "ON" if enabled else "OFF"
        detail = "The saved caption will be added to new media." if enabled else "New media will keep its original caption without the saved caption."
        _reply_group_protection(
            message,
            f"Saved caption addition is now <b>{status}</b> for this group. {detail}",
            vanish=True,
        )
        return
    if action:
        _reply_group_protection(message, "Use /cp on to add the saved caption or /cp off to skip it.", vanish=True)
        return

    enabled = get_group_caption_append_enabled(chat_id)
    status = "ON" if enabled else "OFF"
    _reply_group_protection(
        message,
        f"Saved caption addition is <b>{status}</b> for this group.\nUse /cp on or /cp off to change it.",
        vanish=True,
    )


def _reply_group_spoiler(message, text, vanish=True):
    response = bot.reply_to(message, text)
    if vanish:
        for target_id in (getattr(message, "message_id", None), getattr(response, "message_id", None)):
            if target_id is None:
                continue
            timer = threading.Timer(7, _delete_group_message, args=(message.chat.id, target_id))
            timer.daemon = True
            timer.start()
    return response


@bot.message_handler(
    commands=["sp", "sp_on", "sp_off"],
    func=lambda message: bool(message.chat and message.chat.type in ("group", "supergroup")),
)
@bot.channel_post_handler(commands=["sp", "sp_on", "sp_off"])
def configure_group_spoiler(message):
    if not group_media_caption._is_group_admin_media_sender(message):
        _reply_group_spoiler(message, "Only a group admin can change this group's spoiler setting.", vanish=True)
        return

    parts = (message.text or "").split(maxsplit=1)
    command = parts[0].split("@", 1)[0].lstrip("/").lower() if parts else "sp"
    if command == "sp_on":
        action = "on"
    elif command == "sp_off":
        action = "off"
    else:
        action = parts[1].strip().lower() if len(parts) > 1 else ""
    chat_id = message.chat.id
    if action in ("on", "off"):
        enabled = (action == "on")
        set_group_spoiler_effect(chat_id, enabled)
        status = "ON 🎭" if enabled else "OFF 👁️"
        _reply_group_spoiler(
            message,
            f"Spoiler effect for this group is now {status}. This applies to new media reposts.",
            vanish=True,
        )
        return
    if action == "reset":
        reset_group_spoiler_effect(chat_id)
        status = "ON 🎭" if get_spoiler_effect(chat_id) else "OFF 👁️"
        _reply_group_spoiler(message, f"This group now follows the default setting: spoiler effect {status}.", vanish=True)
        return
    if action:
        _reply_group_spoiler(message, "Use /sp_on, /sp_off, or /sp reset.", vanish=True)
        return

    enabled = get_spoiler_effect(chat_id)
    source = "group-specific setting" if has_group_spoiler_override(chat_id) else "global default"
    status = "ON 🎭" if enabled else "OFF 👁️"
    _reply_group_spoiler(
        message,
        f"Spoiler effect for this group: {status} ({source}).\n"
        "Use /sp_on or /sp_off to change it, or /sp reset to use the global default.",
        vanish=True,
    )


def configure_command_menus():
    private_commands = [
        telebot.types.BotCommand("start", "Open the caption bot menu"),
        telebot.types.BotCommand("setcap", "Set the media caption"),
        telebot.types.BotCommand("deletecap", "Delete the saved caption"),
    ]
    group_commands = [
        telebot.types.BotCommand("cc", "Custom caption; reply with /cc r to reset"),
        telebot.types.BotCommand("rs", "Confirm and resend a forwardable copy"),
        telebot.types.BotCommand("cp", "Turn saved caption addition on or off"),
        telebot.types.BotCommand("rich", "Choose rich or standard captions for this group"),
        telebot.types.BotCommand("protection_on", "Protect new reposts in this group"),
        telebot.types.BotCommand("protection_off", "Allow forwarding of new reposts in this group"),
        telebot.types.BotCommand("sp", "Spoiler effect; /sp_on or /sp_off to toggle"),
        telebot.types.BotCommand("sp_on", "Enable spoiler overlay on group media"),
        telebot.types.BotCommand("sp_off", "Disable spoiler overlay on group media"),
    ]
    bot.set_my_commands(private_commands, scope=telebot.types.BotCommandScopeAllPrivateChats())
    bot.set_my_commands(group_commands, scope=telebot.types.BotCommandScopeAllGroupChats())
    bot.set_my_commands(
        [
            telebot.types.BotCommand("cc", "Custom caption; reply with /cc r to reset"),
            telebot.types.BotCommand("rs", "Confirm and resend a forwardable copy"),
            telebot.types.BotCommand("cp", "Turn saved caption addition on or off"),
            telebot.types.BotCommand("rich", "Choose rich or standard captions for this group"),
            telebot.types.BotCommand("protection_on", "Protect new reposts in this group"),
            telebot.types.BotCommand("protection_off", "Allow forwarding of new reposts in this group"),
            telebot.types.BotCommand("sp", "Spoiler effect; /sp_on or /sp_off to toggle"),
            telebot.types.BotCommand("sp_on", "Enable spoiler overlay on group media"),
            telebot.types.BotCommand("sp_off", "Disable spoiler overlay on group media"),
        ],
        scope=telebot.types.BotCommandScopeAllChatAdministrators(),
    )


def _schedule_delete(chat_id, message_id, delay):
    # Replacement media is intentionally kept. The handler's notification
    # messages are not scheduled for deletion in this standalone deployment.
    return None


group_media_caption.configure(
    bot_client=bot,
    anonymous_bot_id=int(os.getenv("GROUP_ANONYMOUS_BOT_ID", "1087968824")),
    get_caption=get_caption,
    schedule_delete=_schedule_delete,
    get_protected_content=get_protected_content,
    get_spoiler_effect=get_spoiler_effect,
    get_album_link_message=get_album_link_message,
    set_album_link_message=set_album_link_message,
    get_button_style=get_caption_button_style,
    set_button_style=set_caption_button_style,
    get_rich_caption_mode=get_group_rich_caption_mode,
    get_caption_append_enabled=get_group_caption_append_enabled,
)
group_media_caption.register_handlers()


if __name__ == "__main__":
    mode = os.getenv("BOT_MODE", "polling").strip().lower()
    if mode == "webhook":
        raise SystemExit("Start this app with 'python web.py' for production webhook mode.")
    print("Starting bot in local polling mode (use 'python web.py' for production webhook)...", flush=True)
    try:
        bot.remove_webhook()
        configure_command_menus()
        print("Bot is listening for updates via polling...", flush=True)
        bot.infinity_polling(skip_pending=True)
    except Exception as exc:
        raise SystemExit(f"Polling stopped: {exc}")
