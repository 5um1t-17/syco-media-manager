"""Group media caption enforcement and ordered reposting."""

import time
import random
import re
import html
import secrets
from copy import copy
from queue import Queue, Empty
from html.parser import HTMLParser
from threading import Lock, RLock, Thread, Timer

import telebot
from telebot.types import InputMediaPhoto, InputMediaVideo, InputMediaAudio, InputMediaDocument

GROUP_MEDIA_ALBUM_SETTLE_SECONDS = 1.5
GROUP_MEDIA_REPOST_SETTLE_SECONDS = 2.0
GROUP_ADMIN_CACHE_SECONDS = 60
GROUP_REPOST_MIN_INTERVAL_SECONDS = 3.1
GROUP_REPOST_MAX_FLOOD_RETRIES = 3

_group_media_album_batches = {}
_group_media_album_lock = RLock()
_group_media_repost_queues = {}
_group_media_repost_queue_lock = RLock()
_group_admin_status_cache = {}
_group_admin_status_lock = RLock()
_bot_delete_permission_cache = {}
_group_repost_send_slots = {}
_group_repost_send_slots_lock = Lock()
_reaction_queues = {}
_reaction_queues_lock = Lock()
_custom_caption_pending = {}
_custom_caption_pending_lock = Lock()
_resend_pending = {}
_resend_pending_lock = Lock()
_last_reaction_by_chat = {}
_last_reaction_lock = Lock()
REACTION_EMOJIS = ('🔥', '⚡', '💋', '❤‍🔥')
REACTION_INTERVAL_SECONDS = 1.1
bot = None
GROUP_ANONYMOUS_BOT_ID = 1087968824
caption_getter = lambda: ""
protected_content_getter = lambda: True
schedule_delete_fn = lambda chat_id, message_id, delay: None
admin_reply_vanish_seconds = 90

def configure(bot_client, anonymous_bot_id, get_caption, schedule_delete, reply_vanish_seconds=90, get_protected_content=None):
    global bot, GROUP_ANONYMOUS_BOT_ID, caption_getter, protected_content_getter, schedule_delete_fn, admin_reply_vanish_seconds
    bot = bot_client
    GROUP_ANONYMOUS_BOT_ID = anonymous_bot_id
    caption_getter = get_caption
    protected_content_getter = get_protected_content or (lambda: True)
    schedule_delete_fn = schedule_delete
    admin_reply_vanish_seconds = reply_vanish_seconds

def register_handlers():
    media_types = ['photo', 'video', 'document', 'audio', 'animation', 'voice']
    media_filter = lambda message: _is_group_admin_media_sender(message) and _message_has_supported_media(message)
    bot.message_handler(content_types=media_types, func=media_filter)(handle_configured_admin_group_media)
    bot.message_handler(commands=['cc'], func=_is_group_admin_command)(handle_custom_caption_command)
    bot.message_handler(content_types=['text'], func=_has_pending_custom_caption)(handle_custom_caption_input)
    bot.message_handler(commands=['rs'], func=_is_group_admin_command)(handle_resend_command)
    # Channel posts are delivered through a separate update type from group messages.
    bot.channel_post_handler(content_types=media_types)(handle_configured_admin_group_media)
    bot.channel_post_handler(commands=['cc'])(handle_custom_caption_command)
    bot.channel_post_handler(content_types=['text'], func=_has_pending_custom_caption)(handle_custom_caption_input)
    bot.callback_query_handler(
        func=lambda call: isinstance(call.data, str) and call.data.startswith(('rs:send:', 'rs:cancel:'))
    )(handle_resend_confirmation)


def _is_group_admin_command(message):
    return bool(
        message.chat
        and message.chat.type in ('group', 'supergroup')
        and _is_group_admin_media_sender(message)
    )


def _custom_caption_actor_key(message):
    if message.chat.type == 'channel':
        # Channel posts are authored by channel admins, but Telegram hides which admin.
        return ('channel', message.chat.id)
    sender_chat = getattr(message, 'sender_chat', None)
    if sender_chat and sender_chat.id == message.chat.id:
        return ('anonymous_chat_admin', sender_chat.id)
    if message.from_user:
        # GroupAnonymousBot's shared ID also lets anonymous admins complete the flow.
        return ('user', message.from_user.id)
    return None


def _pending_key(message):
    actor_key = _custom_caption_actor_key(message)
    return (message.chat.id, actor_key) if actor_key is not None else None


def _delete_message_now(chat_id, message_id):
    if not message_id:
        return
    try:
        bot.delete_message(chat_id, message_id)
    except Exception as error:
        print(f"[group-media-caption] couldn't delete workflow message chat={chat_id} message={message_id}: {error}", flush=True)


def _delete_after(chat_id, message_id, delay=7):
    timer = Timer(delay, _delete_message_now, args=(chat_id, message_id))
    timer.daemon = True
    timer.start()


def _resend_confirmation_markup(token):
    markup = telebot.types.InlineKeyboardMarkup()
    markup.row(
        telebot.types.InlineKeyboardButton("📤 Send unprotected copy", callback_data=f"rs:send:{token}"),
        telebot.types.InlineKeyboardButton("Cancel", callback_data=f"rs:cancel:{token}"),
    )
    return markup


def _expire_resend_confirmation(token, expires_at):
    with _resend_pending_lock:
        pending = _resend_pending.get(token)
        if not pending or pending['expires_at'] != expires_at:
            return
        _resend_pending.pop(token, None)
    _delete_message_now(pending['chat_id'], pending.get('command_message_id'))
    _delete_message_now(pending['chat_id'], pending.get('prompt_message_id'))


def _send_unprotected_copy(chat_id, source):
    # Send as a standalone post so the forwardable copy doesn't inherit a
    # reply link to the protected source. Preserve forum topic placement.
    reply_kwargs = {'protect_content': False}
    thread_id = getattr(source, 'message_thread_id', None)
    if thread_id is not None:
        reply_kwargs['message_thread_id'] = thread_id

    content_type = getattr(source, 'content_type', None)
    if content_type == 'text' and getattr(source, 'text', None) is not None:
        return bot.send_message(
            chat_id,
            source.text,
            entities=getattr(source, 'entities', None) or None,
            **reply_kwargs,
        )

    file_kind, file_id = _get_group_media_file(source)
    if file_kind and file_id:
        caption_html = _caption_for_unprotected_copy(source)
        kwargs = dict(reply_kwargs)
        if caption_html:
            kwargs['caption'] = caption_html
            kwargs['parse_mode'] = 'HTML'
        if file_kind == 'photo':
            kwargs['has_spoiler'] = bool(getattr(source, 'has_media_spoiler', False))
            return bot.send_photo(chat_id, file_id, **kwargs)
        if file_kind == 'video':
            kwargs['has_spoiler'] = bool(getattr(source, 'has_media_spoiler', False))
            cover_id = _get_video_cover_file_id(source)
            if cover_id:
                kwargs['cover'] = cover_id
            return bot.send_video(chat_id, file_id, **kwargs)
        if file_kind == 'animation':
            kwargs['has_spoiler'] = bool(getattr(source, 'has_media_spoiler', False))
            return bot.send_animation(chat_id, file_id, **kwargs)
        send_method = {
            'document': bot.send_document,
            'audio': bot.send_audio,
            'voice': bot.send_voice,
        }.get(file_kind)
        if send_method:
            return send_method(chat_id, file_id, **kwargs)

    if content_type == 'sticker' and getattr(source, 'sticker', None):
        return bot.send_sticker(chat_id, source.sticker.file_id, **reply_kwargs)
    if content_type == 'video_note' and getattr(source, 'video_note', None):
        return bot.send_video_note(chat_id, source.video_note.file_id, **reply_kwargs)
    raise ValueError(f"unsupported message type for /rs: {content_type or 'unknown'}")


def _caption_for_unprotected_copy(source):
    original_caption = getattr(source, 'caption', None)
    original_entities = getattr(source, 'caption_entities', None)
    original_html = _caption_as_html(original_caption, original_entities)
    saved_caption = caption_getter()
    if not saved_caption:
        return original_html
    saved_text = _caption_visible_text(saved_caption)
    original_text = _caption_visible_text(original_html)
    if saved_text and original_text.endswith(saved_text):
        return _replace_saved_caption_suffix(
            original_caption or '',
            original_entities,
            saved_text,
            saved_caption,
        )
    combined = _append_saved_caption_html(original_caption, original_entities, saved_caption)
    if len(_caption_visible_text(combined)) > 1024:
        raise ValueError("combined source and saved captions exceed Telegram's 1024 character limit")
    return combined


def _replace_saved_caption_suffix(original_caption, entities, saved_text, saved_caption_html):
    prefix_text = original_caption[:-len(saved_text)]
    if not prefix_text.strip():
        return saved_caption_html

    # Telegram entity offsets are UTF-16 code units. Clip entities to the prefix
    # before rebuilding it, so formatting from the old suffix cannot leak over.
    prefix_boundary = len(prefix_text.encode('utf-16-le')) // 2
    prefix_entities = []
    for entity in entities or []:
        offset = getattr(entity, 'offset', 0)
        length = getattr(entity, 'length', 0)
        if offset >= prefix_boundary or length <= 0:
            continue
        clipped = copy(entity)
        clipped.length = min(length, prefix_boundary - offset)
        prefix_entities.append(clipped)
    prefix_html = _caption_as_html(prefix_text, prefix_entities or None)
    separator = '' if prefix_text.endswith(('\n', '\r')) else '\n\n'
    return f"{prefix_html}{separator}{saved_caption_html}"


def handle_resend_command(message):
    chat = getattr(message, 'chat', None)
    if not chat or chat.type not in ('group', 'supergroup'):
        return
    target = getattr(message, 'reply_to_message', None)
    command_id = getattr(message, 'message_id', None)
    if target is None:
        _delete_message_now(chat.id, command_id)
        notice = bot.send_message(
            chat.id,
            "Reply to a protected message with /rs to send a forwardable copy. The original will stay.",
            protect_content=bool(protected_content_getter(chat.id)),
            message_thread_id=getattr(message, 'message_thread_id', None),
        )
        _delete_after(chat.id, notice.message_id)
        return

    token = secrets.token_hex(8)
    prompt = bot.send_message(
        chat.id,
        "Send one unprotected copy of this message? The original stays, and this won't change protection for future bot posts.",
        protect_content=bool(protected_content_getter(chat.id)),
        reply_markup=_resend_confirmation_markup(token),
        message_thread_id=getattr(message, 'message_thread_id', None),
    )
    expires_at = time.monotonic() + 300
    pending = {
        'chat_id': chat.id,
        'target': target,
        'command_message_id': command_id,
        'prompt_message_id': prompt.message_id,
        'thread_id': getattr(message, 'message_thread_id', None),
        'initiator_user_id': (
            message.from_user.id
            if message.from_user and message.from_user.id != GROUP_ANONYMOUS_BOT_ID
            else None
        ),
        'expires_at': expires_at,
    }
    with _resend_pending_lock:
        _resend_pending[token] = pending
    _delete_message_now(chat.id, command_id)
    timer = Timer(300, _expire_resend_confirmation, args=(token, expires_at))
    timer.daemon = True
    timer.start()


def handle_resend_confirmation(call):
    user = getattr(call, 'from_user', None)
    prompt = getattr(call, 'message', None)
    data = getattr(call, 'data', '') or ''
    parts = data.split(':', 2)
    if len(parts) != 3 or not user or not prompt or not prompt.chat:
        bot.answer_callback_query(call.id, "Invalid action")
        return
    action, token = parts[1], parts[2]
    with _resend_pending_lock:
        pending = _resend_pending.get(token)
    if not pending or pending['chat_id'] != prompt.chat.id:
        bot.answer_callback_query(call.id, "This request expired")
        return
    try:
        member = bot.get_chat_member(prompt.chat.id, user.id)
        is_admin = getattr(member, 'status', None) in ('administrator', 'creator')
    except Exception:
        is_admin = False
    if not is_admin or (pending['initiator_user_id'] and pending['initiator_user_id'] != user.id):
        bot.answer_callback_query(call.id, "Admins only")
        return

    with _resend_pending_lock:
        pending = _resend_pending.pop(token, None)
    if not pending:
        bot.answer_callback_query(call.id, "This request expired")
        return
    bot.answer_callback_query(call.id, "Sending" if action == 'send' else "Cancelled")
    _delete_message_now(pending['chat_id'], pending.get('command_message_id'))
    _delete_message_now(pending['chat_id'], pending.get('prompt_message_id'))
    if action != 'send':
        return
    try:
        _send_unprotected_copy(pending['chat_id'], pending['target'])
    except Exception as error:
        print(f"[group-media-caption] /rs failed chat={pending['chat_id']}: {error}", flush=True)
        notice = bot.send_message(
            pending['chat_id'],
            "I couldn't resend that message. Telegram may not allow this message type to be copied.",
            protect_content=bool(protected_content_getter(pending['chat_id'])),
            message_thread_id=pending.get('thread_id'),
        )
        _delete_after(pending['chat_id'], notice.message_id)


def _expire_custom_caption(key, target_message_id, expires_at):
    with _custom_caption_pending_lock:
        pending = _custom_caption_pending.get(key)
        if not pending or pending['target_message_id'] != target_message_id or pending['expires_at'] != expires_at:
            return
        _custom_caption_pending.pop(key, None)
    _delete_message_now(key[0], pending.get('prompt_message_id'))


def _has_pending_custom_caption(message):
    if not message.chat or message.chat.type not in ('group', 'supergroup', 'channel'):
        return False
    if message.chat.type != 'channel' and not _is_group_admin_media_sender(message):
        return False
    key = _pending_key(message)
    if key is None:
        return False
    with _custom_caption_pending_lock:
        pending = _custom_caption_pending.get(key)
        if pending and pending['expires_at'] <= time.monotonic():
            _custom_caption_pending.pop(key, None)
            pending = None
    if pending and pending.get('prompt_message_id'):
        _delete_message_now(message.chat.id, pending['prompt_message_id'])
    return pending is not None


def _is_bot_authored_media(message):
    if not _message_has_supported_media(message):
        return False
    if getattr(getattr(message, 'chat', None), 'type', None) == 'channel':
        # Channel-post updates can omit `from_user`; a channel admin's /cc reply
        # is the authorization boundary, and Telegram still checks edit rights.
        return True
    try:
        bot_id = bot.get_me().id
    except Exception as error:
        print(f"[group-media-caption] couldn't verify bot identity for /cc: {error}", flush=True)
        return False
    sender = getattr(message, 'from_user', None)
    return bool(sender and sender.id == bot_id)


def handle_custom_caption_command(message):
    chat = getattr(message, 'chat', None)
    if not chat or chat.type not in ('group', 'supergroup', 'channel'):
        return
    command_message = message
    target = getattr(message, 'reply_to_message', None)
    if not target or not _is_bot_authored_media(target):
        _delete_message_now(chat.id, command_message.message_id)
        prompt = bot.send_message(
            chat.id,
            "Reply to one of my media posts with /cc to change its caption.",
            message_thread_id=getattr(message, 'message_thread_id', None),
        )
        timer = Timer(7, _delete_message_now, args=(chat.id, prompt.message_id))
        timer.daemon = True
        timer.start()
        return

    command_parts = (getattr(command_message, 'text', None) or '').split(maxsplit=1)
    command_argument = command_parts[1].split(maxsplit=1)[0].split('@', 1)[0].casefold() if len(command_parts) > 1 else ''
    if command_argument in ('r', 'reset'):
        _delete_message_now(chat.id, command_message.message_id)
        pending_key = _pending_key(message)
        with _custom_caption_pending_lock:
            old_pending = _custom_caption_pending.pop(pending_key, None) if pending_key else None
        if old_pending:
            _delete_message_now(chat.id, old_pending.get('prompt_message_id'))
        saved_caption = caption_getter() or ''
        saved_caption_text = _caption_visible_text(saved_caption)
        if (getattr(target, 'caption', None) or '') == saved_caption_text:
            return
        try:
            bot.edit_message_caption(
                saved_caption,
                chat_id=chat.id,
                message_id=target.message_id,
                parse_mode='HTML',
            )
        except Exception as error:
            print(
                f"[group-media-caption] custom caption reset failed chat={chat.id} "
                f"message={target.message_id}: {error}",
                flush=True,
            )
            notice = bot.send_message(
                chat.id,
                "I couldn't reset that media caption. Check that I sent the media and have permission to edit it.",
                message_thread_id=getattr(message, 'message_thread_id', None),
            )
            timer = Timer(7, _delete_message_now, args=(chat.id, notice.message_id))
            timer.daemon = True
            timer.start()
        return

    key = _pending_key(message)
    if key is None:
        _delete_message_now(chat.id, command_message.message_id)
        return
    current_caption = getattr(target, 'caption', None) or ''
    saved_caption = caption_getter()
    saved_caption_text = _caption_visible_text(saved_caption)
    if saved_caption_text and current_caption.endswith(saved_caption_text):
        current_caption = current_caption[:-len(saved_caption_text)].rstrip()
    current_display = html.escape(current_caption) if current_caption else '<i>None</i>'
    prompt = bot.send_message(
        chat.id,
        "Current custom caption:\n\n" + current_display +
        "\n\nSend the replacement caption. I’ll keep the saved caption below it and edit this media in place. Send /cancel to stop.",
        parse_mode='HTML',
        message_thread_id=getattr(message, 'message_thread_id', None),
    )
    expires_at = time.monotonic() + 300
    pending = {
        'target_message_id': target.message_id,
        'prompt_message_id': prompt.message_id,
        'expires_at': expires_at,
    }
    with _custom_caption_pending_lock:
        previous = _custom_caption_pending.get(key)
        _custom_caption_pending[key] = pending
    if previous:
        _delete_message_now(chat.id, previous.get('prompt_message_id'))
    timer = Timer(300, _expire_custom_caption, args=(key, target.message_id, expires_at))
    timer.daemon = True
    timer.start()
    _delete_message_now(chat.id, command_message.message_id)


def _custom_caption_as_html(message):
    text = (getattr(message, 'text', None) or '').strip()
    if re.search(r"</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|a|tg-spoiler|span)\b", text, re.IGNORECASE):
        return text
    return telebot.formatting.apply_html_entities(text, getattr(message, 'entities', None) or None)


def handle_custom_caption_input(message):
    key = _pending_key(message)
    if key is None:
        return
    with _custom_caption_pending_lock:
        pending = _custom_caption_pending.pop(key, None)
    if not pending:
        return

    _delete_message_now(message.chat.id, message.message_id)
    _delete_message_now(message.chat.id, pending.get('prompt_message_id'))
    text = (getattr(message, 'text', None) or '').strip()
    cancel_command = text.split(maxsplit=1)[0].split('@', 1)[0].casefold() if text else ''
    if cancel_command in ('/cancel', 'cancel', '/cancle', 'cancle'):
        return
    if not text:
        return

    custom_html = _custom_caption_as_html(message)
    saved_caption = caption_getter()
    full_caption = f"{custom_html}\n\n{saved_caption}" if saved_caption else custom_html
    if len(_caption_visible_text(full_caption)) > 1024:
        notice = bot.send_message(
            message.chat.id,
            "That caption is too long for Telegram. Run /cc again with a shorter custom caption.",
            message_thread_id=getattr(message, 'message_thread_id', None),
        )
        timer = Timer(7, _delete_message_now, args=(message.chat.id, notice.message_id))
        timer.daemon = True
        timer.start()
        return
    try:
        bot.edit_message_caption(
            full_caption,
            chat_id=message.chat.id,
            message_id=pending['target_message_id'],
            parse_mode='HTML',
        )
    except Exception as error:
        print(
            f"[group-media-caption] custom caption edit failed chat={message.chat.id} "
            f"message={pending['target_message_id']}: {error}",
            flush=True,
        )
        notice = bot.send_message(
            message.chat.id,
            "I couldn't edit that media caption. Check that I sent the media and have permission to edit it.",
            message_thread_id=getattr(message, 'message_thread_id', None),
        )
        timer = Timer(7, _delete_message_now, args=(message.chat.id, notice.message_id))
        timer.daemon = True
        timer.start()

def _is_group_admin_media_sender(message):
    if not message.chat or message.chat.type not in ('group', 'supergroup', 'channel'):
        return False
    # Channel posts are published by channel admins. The bot only receives
    # channel_post updates when it has been added to that channel.
    if message.chat.type == 'channel':
        return True
    # Telegram hides the real sender when an admin posts anonymously. In that
    # case the message is sent as the group itself, which is only available to
    # admins using the group's anonymous posting mode.
    sender_chat = getattr(message, 'sender_chat', None)
    if sender_chat and sender_chat.id == message.chat.id:
        return True
    if not message.from_user:
        return False
    # Some Telegram updates identify anonymous group admins through the
    # GroupAnonymousBot user instead of (or in addition to) sender_chat.
    if message.from_user.id == GROUP_ANONYMOUS_BOT_ID:
        return True
    if message.from_user.is_bot:
        return False
    key = (message.chat.id, message.from_user.id)
    now = time.monotonic()
    with _group_admin_status_lock:
        cached = _group_admin_status_cache.get(key)
        if cached and cached[0] > now:
            return cached[1]
    try:
        member = bot.get_chat_member(message.chat.id, message.from_user.id)
        is_admin = getattr(member, 'status', None) in ('administrator', 'creator')
    except Exception as e:
        print(f"[group-media-caption] couldn't verify sender admin status chat={message.chat.id} user={message.from_user.id}: {e}")
        return False
    with _group_admin_status_lock:
        _group_admin_status_cache[key] = (now + GROUP_ADMIN_CACHE_SECONDS, is_admin)
        if not is_admin:
            # Do not retain a negative result: a regular member may be promoted
            # moments later, and their next media must be checked against Telegram.
            _group_admin_status_cache.pop(key, None)
        expired = [cache_key for cache_key, value in _group_admin_status_cache.items() if value[0] <= now]
        for cache_key in expired:
            _group_admin_status_cache.pop(cache_key, None)
    if not is_admin:
        print(f"[group-media-caption] sender is not currently a group admin chat={message.chat.id} user={message.from_user.id} status={getattr(member, 'status', '?')}")
    return is_admin

def _message_has_supported_media(message):
    return any(getattr(message, attr, None) for attr in ('photo', 'video', 'document', 'audio', 'animation', 'voice'))

def _get_group_media_file(message):
    if getattr(message, 'photo', None):
        return 'photo', message.photo[-1].file_id
    for kind in ('video', 'document', 'audio', 'animation', 'voice'):
        media = getattr(message, kind, None)
        if media:
            return kind, media.file_id
    return None, None

def _get_video_cover_file_id(message):
    """Return only a Bot API video cover that can be reused as a video cover."""
    video = getattr(message, 'video', None)
    if not video:
        return None
    covers = getattr(video, 'cover', None) or []
    if covers:
        # Telegram's `cover` field is distinct from the legacy `thumbnail` field.
        return covers[-1].file_id
    # Legacy thumbnails have Telegram's Thumbnail file type and cannot be used
    # in the `cover` parameter, which expects a reusable Photo file.
    return None

class _CaptionTextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

def _caption_visible_text(caption_html):
    """Return the visible text in the saved HTML caption for duplicate checks."""
    parser = _CaptionTextExtractor()
    try:
        parser.feed(caption_html or '')
        parser.close()
    except Exception:
        return ''
    return ''.join(parser.parts).strip()

def _caption_as_html(caption, entities=None):
    """Escape existing caption text and retain its Telegram formatting entities."""
    return telebot.formatting.apply_html_entities(caption or '', entities or None)

def _append_saved_caption_html(original_caption, original_entities, saved_caption):
    original_html = _caption_as_html(original_caption, original_entities)
    if not saved_caption:
        return original_html
    return f"{original_html}\n\n{saved_caption}" if original_html else saved_caption

def _caption_already_present(messages, saved_caption):
    saved_text = _caption_visible_text(saved_caption)
    if not saved_text or not messages:
        return False
    return all(
        _caption_visible_text(getattr(message, 'caption', None) or '').endswith(saved_text)
        for message in messages
    )


def _wait_for_group_repost_slot(chat_id):
    """Throttle replacement sends per group to avoid Telegram's group flood limits."""
    now = time.monotonic()
    with _group_repost_send_slots_lock:
        due_at = max(now, _group_repost_send_slots.get(chat_id, 0.0))
        _group_repost_send_slots[chat_id] = due_at + GROUP_REPOST_MIN_INTERVAL_SECONDS
    delay = due_at - now
    if delay > 0:
        time.sleep(delay)


def _telegram_retry_after(error):
    response_data = getattr(error, 'result_json', None)
    if isinstance(response_data, dict):
        parameters = response_data.get('parameters') or {}
        retry_after = parameters.get('retry_after')
        if isinstance(retry_after, (int, float)):
            return max(0.0, float(retry_after))
    match = re.search(r'retry after\s+(\d+(?:\.\d+)?)', str(error), re.IGNORECASE)
    return float(match.group(1)) if match else None


def _send_with_flood_retry(chat_id, send_function, *args, **kwargs):
    for attempt in range(GROUP_REPOST_MAX_FLOOD_RETRIES + 1):
        try:
            return send_function(*args, **kwargs)
        except Exception as error:
            retry_after = _telegram_retry_after(error)
            if retry_after is None or attempt >= GROUP_REPOST_MAX_FLOOD_RETRIES:
                raise
            wait_seconds = retry_after + 0.5
            print(
                f"[group-media-caption] Telegram flood wait; retrying send in {wait_seconds:.1f}s "
                f"(attempt {attempt + 1}/{GROUP_REPOST_MAX_FLOOD_RETRIES})",
                flush=True,
            )
            time.sleep(wait_seconds)
            with _group_repost_send_slots_lock:
                _group_repost_send_slots[chat_id] = max(
                    _group_repost_send_slots.get(chat_id, 0.0),
                    time.monotonic() + GROUP_REPOST_MIN_INTERVAL_SECONDS,
                )


def _reaction_worker(chat_id, reaction_queue):
    while True:
        try:
            message_id = reaction_queue.get(timeout=5)
        except Empty:
            with _reaction_queues_lock:
                if reaction_queue.empty():
                    _reaction_queues.pop(chat_id, None)
                    return
            continue

        try:
            with _last_reaction_lock:
                previous = _last_reaction_by_chat.get(chat_id)
                choices = [emoji for emoji in REACTION_EMOJIS if emoji != previous]
                emoji = random.choice(choices or list(REACTION_EMOJIS))
                _last_reaction_by_chat[chat_id] = emoji
            bot.set_message_reaction(
                chat_id,
                message_id,
                reaction=[telebot.types.ReactionTypeEmoji(emoji)],
                is_big=False,
            )
            print(f"[group-media-caption] reacted chat={chat_id} message={message_id} emoji={emoji}", flush=True)
        except Exception as error:
            print(f"[group-media-caption] couldn't react chat={chat_id} message={message_id}: {error}", flush=True)
        finally:
            reaction_queue.task_done()
        time.sleep(REACTION_INTERVAL_SECONDS)


def _queue_replacement_reaction(chat_id, message_id):
    with _reaction_queues_lock:
        reaction_queue = _reaction_queues.get(chat_id)
        if reaction_queue is None:
            reaction_queue = Queue()
            _reaction_queues[chat_id] = reaction_queue
            Thread(target=_reaction_worker, args=(chat_id, reaction_queue), daemon=True).start()
        reaction_queue.put(message_id)


def _keep_replacement_message(chat_id, message, react=True):
    message_id = getattr(message, 'message_id', None)
    if message_id is not None:
        schedule_delete_fn(chat_id, message_id, None)
        if react:
            _queue_replacement_reaction(chat_id, message_id)

def _bot_can_delete_group_messages(chat_id):
    now = time.monotonic()
    with _group_admin_status_lock:
        cached = _bot_delete_permission_cache.get(chat_id)
        if cached and cached[0] > now:
            return cached[1]
    try:
        bot_id = getattr(getattr(bot, 'user', None), 'id', None) or bot.get_me().id
        member = bot.get_chat_member(chat_id, bot_id)
        chat = bot.get_chat(chat_id)
        can_delete = getattr(member, 'status', None) == 'creator'
        if getattr(member, 'status', None) == 'administrator':
            can_delete = bool(getattr(member, 'can_delete_messages', False))
            # Reposting a channel post requires post permission; replacing the
            # original also requires delete permission.
            if getattr(chat, 'type', None) == 'channel':
                can_delete = can_delete and bool(getattr(member, 'can_post_messages', False))
    except Exception as e:
        print(f"[group-media-caption] couldn't verify bot delete permission chat={chat_id}: {e}")
        return False
    with _group_admin_status_lock:
        _bot_delete_permission_cache[chat_id] = (now + GROUP_ADMIN_CACHE_SECONDS, can_delete)
    return can_delete

def _repost_group_media(messages):
    messages = sorted(messages, key=lambda item: item.message_id)
    if not messages:
        return
    chat_id = messages[0].chat.id
    saved_caption = caption_getter()
    if not saved_caption:
        print(f"[group-media-caption] skipped chat={chat_id}: no saved caption is configured")
        try:
            bot.reply_to(messages[0], "ℹ️ No saved media caption is set yet. A configured bot admin must set one with /setmediacaption in a private chat.")
        except Exception as reply_error:
            print(f"[group-media-caption] couldn't notify sender chat={chat_id}: {reply_error}")
        return
    if _caption_already_present(messages, saved_caption):
        print(f"[group-media-caption] already present chat={chat_id} messages={len(messages)}; leaving source unchanged")
        return
    if not _bot_can_delete_group_messages(chat_id):
        print(f"[group-media-caption] skipped chat={chat_id}: bot needs Delete Messages permission to replace the source")
        try:
            bot.reply_to(
                messages[0],
                "⚠️ I couldn't replace this media. Please grant me the Telegram admin permission to delete messages, then try again.",
            )
        except Exception as reply_error:
            print(f"[group-media-caption] couldn't notify sender chat={chat_id}: {reply_error}")
        return

    try:
        if len(messages) == 1:
            message = messages[0]
            caption_html = _append_saved_caption_html(
                message.caption,
                getattr(message, 'caption_entities', None),
                saved_caption,
            )
            if len(_caption_visible_text(caption_html)) > 1024:
                print(f"[group-media-caption] skipped chat={chat_id} message={message.message_id}: combined caption exceeds 1024 characters")
                bot.reply_to(message, "⚠️ The combined caption is too long for Telegram, so I left the original media unchanged.")
                return
            kind, file_id = _get_group_media_file(message)
            send_method = {
                'photo': bot.send_photo,
                'video': bot.send_video,
                'document': bot.send_document,
                'audio': bot.send_audio,
                'animation': bot.send_animation,
                'voice': bot.send_voice,
            }.get(kind)
            if not send_method or not file_id:
                print(f"[group-media-caption] skipped chat={chat_id} message={message.message_id}: unsupported media type")
                return
            kwargs = {"caption": caption_html, "parse_mode": "HTML"}
            kwargs['protect_content'] = bool(protected_content_getter(chat_id))
            # Telegram supports the native spoiler overlay for visual media.
            # Documents, audio, and voice messages have no Bot API spoiler flag.
            if kind in ('photo', 'video', 'animation'):
                kwargs['has_spoiler'] = True
            if kind == 'video':
                cover_file_id = _get_video_cover_file_id(message)
                if cover_file_id:
                    # Reuse only Telegram's existing cover; never download the video.
                    kwargs['cover'] = cover_file_id
            thread_id = getattr(message, 'message_thread_id', None)
            if thread_id is not None:
                kwargs['message_thread_id'] = thread_id
            replied_message = getattr(message, 'reply_to_message', None)
            if replied_message is not None:
                kwargs['reply_to_message_id'] = replied_message.message_id
                kwargs['allow_sending_without_reply'] = True
            # Resend the received file_id so protected-content groups do not
            # block the replacement through copyMessage's forwarding rules.
            _wait_for_group_repost_slot(chat_id)
            replacement = _send_with_flood_retry(chat_id, send_method, chat_id, file_id, **kwargs)
            _keep_replacement_message(chat_id, replacement)
        else:
            media_items = []
            album_protected = bool(protected_content_getter(chat_id))
            album_thread_id = getattr(messages[0], 'message_thread_id', None)
            for index, item in enumerate(messages):
                kind, file_id = _get_group_media_file(item)
                if not file_id:
                    print(f"[group-media-caption] skipped album chat={chat_id}: unsupported media item {item.message_id}")
                    return
                original_caption = getattr(item, 'caption', None)
                original_entities = getattr(item, 'caption_entities', None)
                if _caption_already_present([item], saved_caption):
                    caption = _replace_saved_caption_suffix(
                        original_caption or '',
                        original_entities,
                        _caption_visible_text(saved_caption),
                        saved_caption,
                    )
                else:
                    caption = _append_saved_caption_html(original_caption, original_entities, saved_caption)
                if len(_caption_visible_text(caption)) > 1024:
                    print(f"[group-media-caption] skipped album chat={chat_id}: caption exceeds 1024 characters on item {item.message_id}")
                    bot.reply_to(messages[0], "⚠️ An album caption is too long for Telegram, so I left the original album unchanged.")
                    return
                if kind == 'photo':
                    media = InputMediaPhoto(file_id, caption=caption, parse_mode='HTML', has_spoiler=True)
                elif kind == 'video':
                    cover_file_id = _get_video_cover_file_id(item)
                    media = InputMediaVideo(
                        file_id,
                        caption=caption,
                        parse_mode='HTML',
                        has_spoiler=True,
                        cover=cover_file_id,
                    )
                elif kind == 'audio':
                    media = InputMediaAudio(file_id, caption=caption, parse_mode='HTML')
                else:
                    media = InputMediaDocument(file_id, caption=caption, parse_mode='HTML')
                media_items.append(media)
            kwargs = {}
            kwargs['protect_content'] = album_protected
            if album_thread_id is not None:
                kwargs['message_thread_id'] = album_thread_id
            replied_message = getattr(messages[0], 'reply_to_message', None)
            if replied_message is not None:
                kwargs['reply_to_message_id'] = replied_message.message_id
                kwargs['allow_sending_without_reply'] = True
            _wait_for_group_repost_slot(chat_id)
            replacements = _send_with_flood_retry(chat_id, bot.send_media_group, chat_id, media_items, **kwargs)
            for index, replacement in enumerate(replacements or []):
                # Telegram treats an album as one reaction target; react only
                # to its first replacement message.
                _keep_replacement_message(chat_id, replacement, react=(index == 0))

        # Delete the source only after Telegram confirms the replacement was sent.
        for message in messages:
            try:
                bot.delete_message(chat_id, message.message_id)
            except Exception as delete_error:
                print(f"[group-media-caption] replacement sent but couldn't delete source chat={chat_id} message={message.message_id}: {delete_error}")
        print(f"[group-media-caption] reposted media chat={chat_id} source_messages={len(messages)}")
    except Exception as e:
        print(f"[group-media-caption] could not replace media in chat={chat_id}: {e}")
        try:
            bot.reply_to(messages[0], "⚠️ I couldn't append the saved caption to this media. Please check that the saved caption uses valid Telegram HTML.")
        except Exception as reply_error:
            print(f"[group-media-caption] couldn't notify sender chat={chat_id}: {reply_error}")

def _drain_group_media_repost_queue(chat_id):
    while True:
        with _group_media_repost_queue_lock:
            state = _group_media_repost_queues.get(chat_id)
            if not state:
                return
            if not state['ready_units']:
                state['worker_active'] = False
                if not state['pending_units']:
                    _group_media_repost_queues.pop(chat_id, None)
                return
            unit = state['ready_units'].pop(0)
        try:
            _repost_group_media(unit)
        except Exception as e:
            print(f"[group-media-caption] queued repost failed chat={chat_id}: {e}", flush=True)


def _flush_group_media_repost_batch(chat_id):
    start_worker = False
    with _group_media_repost_queue_lock:
        state = _group_media_repost_queues.get(chat_id)
        if not state:
            return
        state['timer'] = None
        if state['pending_units']:
            state['pending_units'].sort(key=lambda unit: min(item.message_id for item in unit))
            state['ready_units'].extend(state['pending_units'])
            state['pending_units'] = []
        if state['ready_units'] and not state['worker_active']:
            state['worker_active'] = True
            start_worker = True
    if start_worker:
        worker = Thread(target=_drain_group_media_repost_queue, args=(chat_id,), daemon=True)
        worker.start()


def _queue_group_media_repost(messages):
    messages = sorted(messages, key=lambda item: item.message_id)
    if not messages:
        return
    chat_id = messages[0].chat.id
    with _group_media_repost_queue_lock:
        state = _group_media_repost_queues.setdefault(chat_id, {
            'pending_units': [], 'ready_units': [], 'timer': None, 'worker_active': False,
        })
        state['pending_units'].append(messages)
        old_timer = state.get('timer')
        if old_timer:
            old_timer.cancel()
        timer = Timer(GROUP_MEDIA_REPOST_SETTLE_SECONDS, _flush_group_media_repost_batch, args=(chat_id,))
        timer.daemon = True
        state['timer'] = timer
        timer.start()


def _flush_group_media_album(album_key):
    with _group_media_album_lock:
        batch = _group_media_album_batches.pop(album_key, None)
    if batch:
        _queue_group_media_repost(batch['messages'])

def handle_configured_admin_group_media(message):
    print(
        f"[group-media-caption] received group media chat={message.chat.id} "
        f"sender={message.from_user.id if message.from_user else '?'} "
        f"message={message.message_id} album={getattr(message, 'media_group_id', None) or '-'}",
        flush=True,
    )
    media_group_id = getattr(message, 'media_group_id', None)
    if not media_group_id:
        _queue_group_media_repost([message])
        return

    album_key = (message.chat.id, str(media_group_id))
    with _group_media_album_lock:
        batch = _group_media_album_batches.setdefault(album_key, {"messages": [], "timer": None})
        if all(item.message_id != message.message_id for item in batch['messages']):
            batch['messages'].append(message)
        old_timer = batch.get('timer')
        if old_timer:
            old_timer.cancel()
        timer = Timer(GROUP_MEDIA_ALBUM_SETTLE_SECONDS, _flush_group_media_album, args=(album_key,))
        timer.daemon = True
        batch['timer'] = timer
        timer.start()
