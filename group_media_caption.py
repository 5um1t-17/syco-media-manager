"""Group media caption enforcement and ordered reposting."""

import time
import random
import re
import html
import json
import secrets
from io import BytesIO
from bisect import bisect_left
from copy import copy
from queue import Queue, Empty
from types import SimpleNamespace
from html.parser import HTMLParser
from threading import Lock, RLock, Thread, Timer

import telebot
from telebot.types import InputMediaPhoto, InputMediaVideo, InputMediaAudio, InputMediaDocument
from caption_links import caption_rich_text, link_keyboard, normalize_link, rich_button_blocks, rich_text_to_html, set_caption_button_style, split_caption_links, telegram_caption_html

GROUP_MEDIA_ALBUM_SETTLE_SECONDS = 15.0
GROUP_MEDIA_REPOST_SETTLE_SECONDS = 1.5
GROUP_ADMIN_CACHE_SECONDS = 60
GROUP_REPOST_MIN_INTERVAL_SECONDS = 3.1
GROUP_REPOST_MAX_FLOOD_RETRIES = 3
GROUP_REPOST_CAPTION_RETRIES = 3   # retries when captioning/sending a single media fails
GROUP_REPOST_CAPTION_RETRY_DELAY = 2.0  # seconds to wait between caption retries

_group_media_album_batches = {}
_group_media_completed_albums = {}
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
_last_button_style_by_chat = {}
_button_style_lock = RLock()
BUTTON_STYLE_CYCLE = ('success', 'danger')
REACTION_EMOJIS = ('🔥', '⚡', '💋', '❤‍🔥')
REACTION_INTERVAL_SECONDS = 1.1
bot = None
GROUP_ANONYMOUS_BOT_ID = 1087968824
caption_getter = lambda: ""
protected_content_getter = lambda: True
spoiler_effect_getter = lambda chat_id=None: True
schedule_delete_fn = lambda chat_id, message_id, delay: None
album_link_message_getter = lambda chat_id, media_group_id: None
album_link_message_setter = lambda chat_id, media_group_id, message_id, links=(): None
caption_button_style_getter = lambda chat_id: None
caption_button_style_setter = lambda chat_id, style: None
rich_caption_mode_getter = lambda chat_id: True
caption_append_enabled_getter = lambda chat_id: True
admin_reply_vanish_seconds = 90

def configure(bot_client, anonymous_bot_id, get_caption, schedule_delete, reply_vanish_seconds=90, get_protected_content=None, get_spoiler_effect=None, get_album_link_message=None, set_album_link_message=None, get_button_style=None, set_button_style=None, get_rich_caption_mode=None, get_caption_append_enabled=None):
    global bot, GROUP_ANONYMOUS_BOT_ID, caption_getter, protected_content_getter, schedule_delete_fn, admin_reply_vanish_seconds, spoiler_effect_getter
    global album_link_message_getter, album_link_message_setter, caption_button_style_getter, caption_button_style_setter, rich_caption_mode_getter, caption_append_enabled_getter
    bot = bot_client
    GROUP_ANONYMOUS_BOT_ID = anonymous_bot_id
    caption_getter = get_caption
    protected_content_getter = get_protected_content or (lambda: True)
    spoiler_effect_getter = get_spoiler_effect or (lambda chat_id=None: True)
    schedule_delete_fn = schedule_delete
    admin_reply_vanish_seconds = reply_vanish_seconds
    album_link_message_getter = get_album_link_message or (lambda chat_id, media_group_id: None)
    album_link_message_setter = set_album_link_message or (lambda chat_id, media_group_id, message_id, links=(): None)
    caption_button_style_getter = get_button_style or (lambda chat_id: None)
    caption_button_style_setter = set_button_style or (lambda chat_id, style: None)
    rich_caption_mode_getter = get_rich_caption_mode or (lambda chat_id: True)
    caption_append_enabled_getter = get_caption_append_enabled or (lambda chat_id: True)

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
        err_msg = str(error).lower()
        if "message to delete not found" in err_msg or "message can't be deleted" in err_msg:
            # The message is already deleted (by admin, user, or earlier cleanup)
            return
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


def _merge_links(*groups):
    links = []
    seen = set()
    for group in groups:
        for item in group:
            link = normalize_link(item)
            url = link.url
            if url not in seen and len(links) < 100:
                links.append(link)
                seen.add(url)
    return links


def _next_button_style(chat_id):
    with _button_style_lock:
        previous = _last_button_style_by_chat.get(chat_id)
    if previous not in BUTTON_STYLE_CYCLE:
        try:
            previous = caption_button_style_getter(chat_id)
        except Exception as error:
            print(f"[caption-style] couldn't read previous button style chat={chat_id}: {error}", flush=True)
        if previous not in BUTTON_STYLE_CYCLE:
            previous = None
        with _button_style_lock:
            previous = _last_button_style_by_chat.setdefault(chat_id, previous)
    if previous not in BUTTON_STYLE_CYCLE:
        return BUTTON_STYLE_CYCLE[0]
    return BUTTON_STYLE_CYCLE[(BUTTON_STYLE_CYCLE.index(previous) + 1) % len(BUTTON_STYLE_CYCLE)]


def _remember_button_style(chat_id, style):
    with _button_style_lock:
        _last_button_style_by_chat[chat_id] = style
    try:
        caption_button_style_setter(chat_id, style)
    except Exception as error:
        print(f"[caption-style] couldn't save button style chat={chat_id}: {error}", flush=True)


def _style_caption_links(caption_html, links, style):
    styled_html = set_caption_button_style(caption_html, style)
    styled_links = [
        normalize_link((link.label, link.url, style))
        for link in (normalize_link(item) for item in links)
    ]
    return styled_html, styled_links


def _message_url_buttons(message):
    markup = getattr(message, 'reply_markup', None)
    links = [
        normalize_link((button.text, button.url, getattr(button, 'style', None)))
        for row in getattr(markup, 'keyboard', []) or []
        for button in row if getattr(button, 'url', None)
    ]
    rich_message = getattr(message, 'rich_message', None)
    for block in _iter_rich_blocks(getattr(rich_message, 'blocks', []) or []):
        for button in getattr(block, 'buttons', []) or []:
            if getattr(button, 'url', None):
                links.append(normalize_link((button.text, button.url, getattr(button, 'style', None))))
    return links


def _iter_rich_blocks(blocks):
    for block in blocks or []:
        yield block
        yield from _iter_rich_blocks(getattr(block, 'blocks', []) or [])


def _rich_caption_html(message):
    rich_message = getattr(message, 'rich_message', None)
    for block in _iter_rich_blocks(getattr(rich_message, 'blocks', []) or []):
        caption = getattr(block, 'caption', None)
        if caption and getattr(caption, 'text', None):
            return rich_text_to_html(caption.text)
        if getattr(block, 'type', None) == 'paragraph' and getattr(block, 'text', None):
            return rich_text_to_html(block.text)
    return ''


def _rich_block_media(block):
    kind = getattr(block, 'type', None)
    media_object = getattr(block, kind, None) if kind else None
    if kind == 'photo':
        media_object = (media_object or [])[-1] if media_object else None
    file_id = getattr(media_object, 'file_id', None)
    if kind == 'voice_note':
        kind = 'voice'
    return (kind, file_id) if kind in ('photo', 'video', 'animation', 'document', 'audio', 'voice') and file_id else None


def _rich_message_media(message):
    rich_message = getattr(message, 'rich_message', None)
    return next((item for block in _iter_rich_blocks(getattr(rich_message, 'blocks', []) or [])
                 if (item := _rich_block_media(block))), (None, None))


def _rebuild_rich_media_block(block, caption_html=None):
    media_item = _rich_block_media(block)
    if not media_item:
        kind = getattr(block, 'type', None)
        if kind in ('collage', 'slideshow'):
            children = [
                _rebuild_rich_media_block(child)
                for child in (getattr(block, 'blocks', []) or [])
            ]
            children = [child for child in children if child is not None]
            block_type = telebot.types.InputRichBlockCollage if kind == 'collage' else telebot.types.InputRichBlockSlideshow
            return block_type(blocks=children)
        return None
    kind, file_id = media_item
    spoiler = bool(getattr(block, 'has_spoiler', False))
    video_info = getattr(block, 'video', None) if kind == 'video' else None
    message = SimpleNamespace(chat=SimpleNamespace(id=0), video=video_info)
    input_block = _rich_media_block(
        message, kind, file_id, caption_html or '', use_spoiler=spoiler,
    )
    return input_block


def _edit_rich_media_caption(chat_id, message_id, source_message, caption_html):
    _, links = split_caption_links(caption_html)
    original = getattr(source_message, 'rich_message', None)
    blocks = []
    caption_added = False
    for block in getattr(original, 'blocks', []) or []:
        kind = getattr(block, 'type', None)
        if kind in ('collage', 'slideshow'):
            rebuilt = _rebuild_rich_media_block(block, caption_html)
            caption_added = True
        elif _rich_block_media(block):
            rebuilt = _rebuild_rich_media_block(block, caption_html if not caption_added else '')
            caption_added = True
        else:
            continue
        if rebuilt is not None:
            blocks.append(rebuilt)
    caption_block = _rich_caption_block(caption_html)
    if caption_block is not None:
        blocks.append(caption_block)
    blocks.extend(rich_button_blocks(_button_links_outside_caption(caption_html, links)))
    if not any(_rich_block_media(block) for block in _iter_rich_blocks(getattr(original, 'blocks', []) or [])):
        raise ValueError('Rich Message does not contain media that can be edited as a caption')
    bot.edit_message_text(
        chat_id=chat_id,
        message_id=message_id,
        rich_message=telebot.types.InputRichMessage(blocks=blocks),
    )


def _rich_caption_block(caption_html):
    """Render caption text as a regular message paragraph for white text styling."""
    rich_text = caption_rich_text(caption_html)
    return telebot.types.InputRichBlockParagraph(text=rich_text) if rich_text else None


def _button_links_outside_caption(caption_html, links):
    _, caption_links = split_caption_links(caption_html)
    inline_urls = {link.url for link in caption_links}
    return [link for link in links if normalize_link(link).url not in inline_urls]


def _send_rich_message_with_files(chat_id, rich_message, files, **kwargs):
    """Send a Rich Message with multipart files referenced by attach:// URLs."""
    payload = {'chat_id': chat_id, 'rich_message': rich_message.to_json()}
    for key in ('protect_content', 'message_thread_id', 'disable_notification'):
        if kwargs.get(key) is not None:
            payload[key] = kwargs[key]
    reply_parameters = kwargs.get('reply_parameters')
    if reply_parameters is not None:
        payload['reply_parameters'] = reply_parameters.to_json()
    request_files = dict(files)
    for upload in request_files.values():
        upload.file.seek(0)
    result = telebot.apihelper._make_request(
        bot.token, 'sendRichMessage', method='post', params=payload, files=request_files,
    )
    return telebot.types.Message.de_json(result)


def _send_media_group_with_cover_uploads(chat_id, media, **kwargs):
    """Send an album with multipart-uploaded video covers."""
    files = {}
    media_payload = []
    for index, item in enumerate(media):
        item_payload = item.to_dict()
        cover = getattr(item, 'cover', None)
        if isinstance(cover, telebot.types.InputFile):
            attachment_name = f'video_cover_{index}'
            cover.file.seek(0)
            files[attachment_name] = cover
            item_payload['cover'] = f'attach://{attachment_name}'
        media_payload.append(item_payload)

    payload = {'chat_id': chat_id, 'media': json.dumps(media_payload)}
    for key in ('protect_content', 'message_thread_id', 'disable_notification'):
        if kwargs.get(key) is not None:
            payload[key] = kwargs[key]
    reply_parameters = kwargs.get('reply_parameters')
    if reply_parameters is not None:
        payload['reply_parameters'] = reply_parameters.to_json()
    result = telebot.apihelper._make_request(
        bot.token, 'sendMediaGroup', method='post', params=payload, files=files,
    )
    return [telebot.types.Message.de_json(item) for item in result]


def _rich_media_block(message, kind, file_id, caption_html='', use_spoiler=True, use_cover=True, video_info=None, file_attachments=None):
    """Build a media block for Bot API Rich Messages."""
    spoiler = bool(spoiler_effect_getter(message.chat.id)) if use_spoiler else False
    if kind == 'photo':
        media = telebot.types.InputMediaPhoto(file_id, has_spoiler=spoiler)
        return telebot.types.InputRichBlockPhoto(photo=media)
    if kind == 'video':
        kwargs = {'has_spoiler': spoiler}
        video_info = video_info or getattr(message, 'video', None)
        for attribute in ('duration', 'width', 'height'):
            value = getattr(video_info, attribute, None)
            if value is not None:
                kwargs[attribute] = value
        if use_cover:
            cover = _get_video_cover(message)
            if isinstance(cover, telebot.types.InputFile):
                if file_attachments is not None:
                    attachment_name = f'rich_video_cover_{len(file_attachments)}'
                    file_attachments[attachment_name] = cover
                    kwargs['cover'] = f'attach://{attachment_name}'
            elif cover:
                kwargs['cover'] = cover
        return telebot.types.InputRichBlockVideo(
            video=telebot.types.InputMediaVideo(file_id, **kwargs),
        )
    if kind == 'animation':
        return telebot.types.InputRichBlockAnimation(
            animation=telebot.types.InputMediaAnimation(file_id, has_spoiler=spoiler),
        )
    if kind == 'document':
        return telebot.types.InputRichBlockDocument(
            document=telebot.types.InputMediaDocument(file_id),
        )
    if kind == 'audio':
        return telebot.types.InputRichBlockAudio(
            audio=telebot.types.InputMediaAudio(file_id),
        )
    if kind == 'voice':
        return telebot.types.InputRichBlockVoiceNote(
            voice_note=telebot.types.InputMediaVoiceNote(file_id),
        )
    raise ValueError(f"unsupported rich media kind: {kind}")


def _send_rich_media(chat_id, message, kind, file_id, caption_html, links, protect_content=None, reply_to_source=True):
    button_style = _next_button_style(chat_id) if links else None
    if button_style:
        caption_html, links = _style_caption_links(caption_html, links, button_style)
    file_attachments = {}
    blocks = [_rich_media_block(message, kind, file_id, caption_html, file_attachments=file_attachments)]
    caption_block = _rich_caption_block(caption_html)
    if caption_block is not None:
        blocks.append(caption_block)
    blocks.extend(rich_button_blocks(_button_links_outside_caption(caption_html, links)))
    rich_message = telebot.types.InputRichMessage(blocks=blocks)
    kwargs = {
        'protect_content': bool(protected_content_getter(chat_id)) if protect_content is None else protect_content,
    }
    thread_id = getattr(message, 'message_thread_id', None)
    if thread_id is not None:
        kwargs['message_thread_id'] = thread_id
    replied_message = getattr(message, 'reply_to_message', None) if reply_to_source else None
    if replied_message is not None:
        kwargs['reply_parameters'] = telebot.types.ReplyParameters(
            message_id=replied_message.message_id, allow_sending_without_reply=True,
        )
    _wait_for_group_repost_slot(chat_id)
    sender = bot.send_rich_message
    if file_attachments:
        sender = lambda target_chat, payload, **send_kwargs: _send_rich_message_with_files(
            target_chat, payload, file_attachments, **send_kwargs,
        )
    result = _send_with_flood_retry(chat_id, sender, chat_id, rich_message, **kwargs)
    if button_style:
        _remember_button_style(chat_id, button_style)
    return result


def _send_rich_album(chat_id, messages, caption_html, links, protect_content, spoiler_enabled):
    button_style = _next_button_style(chat_id) if links else None
    if button_style:
        caption_html, links = _style_caption_links(caption_html, links, button_style)
    button_links = _button_links_outside_caption(caption_html, links)
    file_attachments = {}
    media_items = []
    for index, message in enumerate(messages):
        kind, file_id = _get_group_media_file(message)
        if not kind or not file_id:
            raise ValueError('media in rich album is missing a reusable file ID')
        media_items.append((message, kind, file_id))

    all_visual = all(kind in ('photo', 'video') for _, kind, _ in media_items)
    if all_visual:
        media_blocks = [
            _rich_media_block(item, kind, file_id, use_spoiler=spoiler_enabled, file_attachments=file_attachments)
            for item, kind, file_id in media_items
        ]
        collage = telebot.types.InputRichBlockCollage(
            blocks=media_blocks,
        )
        blocks = [collage]
    else:
        blocks = [
            _rich_media_block(
                item, kind, file_id, caption_html if index == 0 else '',
                use_spoiler=spoiler_enabled, file_attachments=file_attachments,
            )
            for index, (item, kind, file_id) in enumerate(media_items)
        ]
    caption_block = _rich_caption_block(caption_html)
    if caption_block is not None:
        blocks.append(caption_block)
    blocks.extend(rich_button_blocks(button_links))
    rich_message = telebot.types.InputRichMessage(blocks=blocks)
    kwargs = {'protect_content': protect_content}
    thread_id = getattr(messages[0], 'message_thread_id', None)
    if thread_id is not None:
        kwargs['message_thread_id'] = thread_id
    replied_message = getattr(messages[0], 'reply_to_message', None)
    if replied_message is not None:
        kwargs['reply_parameters'] = telebot.types.ReplyParameters(
            message_id=replied_message.message_id, allow_sending_without_reply=True,
        )
    _wait_for_group_repost_slot(chat_id)
    sender = bot.send_rich_message
    if file_attachments:
        sender = lambda target_chat, payload, **send_kwargs: _send_rich_message_with_files(
            target_chat, payload, file_attachments, **send_kwargs,
        )
    result = _send_with_flood_retry(chat_id, sender, chat_id, rich_message, **kwargs)
    if button_style:
        _remember_button_style(chat_id, button_style)
    return result


def _sync_album_link_message(chat_id, media_group_id, target_id, links, thread_id=None, protected=None):
    """Albums cannot carry keyboards, so keep a linked reply for their buttons."""
    record = album_link_message_getter(chat_id, media_group_id) if media_group_id else None
    existing_id = record.get('message_id') if record else None
    if not links:
        if existing_id:
            bot.delete_message(chat_id, existing_id)
            album_link_message_setter(chat_id, media_group_id, None)
        return
    markup = link_keyboard(links)
    if existing_id:
        try:
            bot.edit_message_reply_markup(chat_id=chat_id, message_id=existing_id, reply_markup=markup)
        except Exception as error:
            if 'message to edit not found' in str(error).lower():
                existing_id = None
            elif 'message is not modified' not in str(error).lower():
                raise
        if existing_id:
            album_link_message_setter(chat_id, media_group_id, existing_id, links)
            return
    kwargs = {
        'reply_markup': markup,
        'reply_to_message_id': target_id,
        'allow_sending_without_reply': False,
        'protect_content': bool(protected_content_getter(chat_id)) if protected is None else protected,
    }
    if thread_id is not None:
        kwargs['message_thread_id'] = thread_id
    _wait_for_group_repost_slot(chat_id)
    sent = _send_with_flood_retry(chat_id, bot.send_message, chat_id, '🔗', **kwargs)
    if media_group_id:
        album_link_message_setter(chat_id, media_group_id, sent.message_id, links)


def _edit_caption_with_links(chat_id, message_id, caption_html, media_group_id=None, thread_id=None, source_message=None):
    display, links = split_caption_links(caption_html)
    if not rich_caption_mode_getter(chat_id):
        try:
            bot.edit_message_caption(
                telegram_caption_html(caption_html),
                chat_id=chat_id,
                message_id=message_id,
                parse_mode='HTML',
                reply_markup=None,
            )
        except Exception as error:
            if 'message is not modified' not in str(error).lower():
                raise
        if media_group_id:
            _sync_album_link_message(chat_id, media_group_id, message_id, [], thread_id)
        return
    if getattr(source_message, 'rich_message', None):
        _edit_rich_media_caption(chat_id, message_id, source_message, caption_html)
        return
    if media_group_id:
        # Keep the original links available if Telegram cannot send the button reply.
        try:
            bot.edit_message_caption(telegram_caption_html(caption_html), chat_id=chat_id, message_id=message_id, parse_mode='HTML')
        except Exception as error:
            if 'message is not modified' not in str(error).lower():
                raise
        try:
            _sync_album_link_message(chat_id, media_group_id, message_id, links, thread_id)
        except Exception as error:
            print(f"[group-media-caption] couldn't update album buttons chat={chat_id}: {error}", flush=True)
            return
        if not links:
            return
        markup = None
    else:
        markup = link_keyboard(links)
    try:
        bot.edit_message_caption(display, chat_id=chat_id, message_id=message_id, parse_mode='HTML', reply_markup=markup)
    except Exception as error:
        if 'message is not modified' not in str(error).lower():
            raise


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
        raw_caption_html = _caption_for_unprotected_copy(source)
        caption_html, links = split_caption_links(raw_caption_html)
        _, saved_links = split_caption_links(caption_getter() or '')
        group_id = getattr(source, 'media_group_id', None)
        album_record = album_link_message_getter(chat_id, group_id) if group_id else None
        album_links = album_record.get('links', []) if album_record else []
        links = _merge_links(links, _message_url_buttons(source), album_links, saved_links)
        if links:
            return _send_rich_media(
                chat_id, source, file_kind, file_id, raw_caption_html, links,
                protect_content=False, reply_to_source=False,
            )
        kwargs = dict(reply_kwargs)
        if caption_html:
            kwargs['caption'] = caption_html
            kwargs['parse_mode'] = 'HTML'
        if file_kind == 'photo':
            kwargs['has_spoiler'] = bool(getattr(source, 'has_media_spoiler', False))
            return bot.send_photo(chat_id, file_id, **kwargs)
        if file_kind == 'video':
            kwargs['has_spoiler'] = bool(getattr(source, 'has_media_spoiler', False))
            cover = _get_video_cover(source)
            if cover:
                kwargs['cover'] = cover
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
    if getattr(source, 'rich_message', None):
        original_html = _rich_caption_html(source)
        original_caption = _caption_visible_text(original_html)
        original_entities = None
    else:
        original_html = _caption_as_html(original_caption, original_entities)
    if not caption_append_enabled_getter(getattr(getattr(source, 'chat', None), 'id', None)):
        return original_html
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
    display, links = split_caption_links(saved_caption)
    display_text = _caption_visible_text(display)
    if links and (not display_text or original_text.endswith(display_text)):
        return original_html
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
    prefix_text, prefix_entities = _remove_linked_caption_lines(prefix_text, prefix_entities)
    prefix_html = _caption_as_html(prefix_text, prefix_entities or None)
    if not prefix_html.strip():
        return saved_caption_html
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
    pending['command_message_id'] = None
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
        saved_caption = (caption_getter() or '') if caption_append_enabled_getter(chat.id) else ''
        try:
            _edit_caption_with_links(
                chat.id, target.message_id, saved_caption,
                getattr(target, 'media_group_id', None), getattr(target, 'message_thread_id', None),
                source_message=target,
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
    if getattr(target, 'rich_message', None):
        current_caption = _caption_visible_text(_rich_caption_html(target))
    saved_caption = caption_getter() if caption_append_enabled_getter(chat.id) else ''
    saved_caption_text = _caption_visible_text(saved_caption)
    if saved_caption_text and current_caption.endswith(saved_caption_text):
        current_caption = current_caption[:-len(saved_caption_text)].rstrip()
    else:
        display, links = split_caption_links(saved_caption)
        display_text = _caption_visible_text(display)
        if links and display_text and current_caption.endswith(display_text):
            current_caption = current_caption[:-len(display_text)].rstrip()
    current_display = html.escape(current_caption) if current_caption else '<i>None</i>'
    prompt = bot.send_message(
        chat.id,
        "Current custom caption:\n\n" + current_display +
        "\n\nSend the replacement caption. I’ll keep the saved caption below it when caption addition is on, then edit this media in place. Send /cancel to stop.",
        parse_mode='HTML',
        message_thread_id=getattr(message, 'message_thread_id', None),
    )
    expires_at = time.monotonic() + 300
    pending = {
        'target_message_id': target.message_id,
        'target_message': target,
        'media_group_id': getattr(target, 'media_group_id', None),
        'thread_id': getattr(target, 'message_thread_id', None),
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
    saved_caption = caption_getter() if caption_append_enabled_getter(message.chat.id) else ''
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
        _edit_caption_with_links(
            message.chat.id, pending['target_message_id'], full_caption,
            pending.get('media_group_id'), pending.get('thread_id'),
            source_message=pending.get('target_message'),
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
    return (
        any(getattr(message, attr, None) for attr in ('photo', 'video', 'document', 'audio', 'animation', 'voice'))
        or _rich_message_media(message) != (None, None)
    )

def _get_group_media_file(message):
    rich_media = _rich_message_media(message)
    if rich_media != (None, None):
        return rich_media
    if getattr(message, 'photo', None):
        return 'photo', message.photo[-1].file_id
    for kind in ('video', 'document', 'audio', 'animation', 'voice'):
        media = getattr(message, kind, None)
        if media:
            return kind, media.file_id
    return None, None

def _get_video_cover(message):
    """Return a reusable cover ID or uploadable copy of a legacy thumbnail."""
    video = getattr(message, 'video', None)
    if not video:
        return None
    covers = getattr(video, 'cover', None) or []
    if covers:
        return covers[-1].file_id
    thumbnail = getattr(video, 'thumbnail', None)
    thumbnail_id = getattr(thumbnail, 'file_id', None) if thumbnail else None
    if not thumbnail_id:
        return None
    try:
        file_info = bot.get_file(thumbnail_id)
        thumbnail_bytes = bot.download_file(file_info.file_path)
        return telebot.types.InputFile(BytesIO(thumbnail_bytes), file_name='video-cover.jpg')
    except Exception as error:
        print(
            f"[group-media-caption] couldn't prepare source video thumbnail as cover: {error}",
            flush=True,
        )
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


def _source_caption_has_link_or_username_line(message):
    caption = getattr(message, 'caption', None) or ''
    entities = getattr(message, 'caption_entities', None)
    cleaned_caption, _ = _remove_linked_caption_lines(caption, entities)
    return cleaned_caption != caption


_CAPTION_LINK_OR_USERNAME = re.compile(
    r'(?i)(?:https?://|www\.|(?:t\.me|telegram\.me)/)[^\s<>]+|'
    r'(?<![\w@])(?:[A-Z0-9-]+\.)+[A-Z]{2,}(?:/[^\s<>]*)?|'
    r'(?<![\w@])@[A-Za-z0-9_]{5,32}\b|[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}'
)


def _remove_linked_caption_lines(caption, entities=None):
    """Remove source-caption lines that contain a URL or an @username."""
    caption = caption or ''
    if not caption:
        return '', []

    utf16_boundaries = [0]
    for character in caption:
        utf16_boundaries.append(utf16_boundaries[-1] + len(character.encode('utf-16-le')) // 2)
    entity_ranges = []
    for entity in entities or []:
        start16 = getattr(entity, 'offset', 0)
        end16 = start16 + getattr(entity, 'length', 0)
        if getattr(entity, 'type', None) in ('url', 'text_link', 'email_address'):
            start = max(0, bisect_left(utf16_boundaries, start16))
            end = min(len(caption), bisect_left(utf16_boundaries, end16))
            if start < end:
                entity_ranges.append((start, end))

    kept_ranges = []
    cursor = 0
    output_parts = []
    output_length16 = 0
    for line in caption.splitlines(keepends=True):
        line_end = cursor + len(line)
        content = line.rstrip('\r\n')
        has_entity_link = any(start < cursor + len(content) and end > cursor for start, end in entity_ranges)
        if not has_entity_link and not _CAPTION_LINK_OR_USERNAME.search(content):
            output_parts.append(line)
            kept_ranges.append((cursor, line_end, output_length16))
            output_length16 += len(line.encode('utf-16-le')) // 2
        cursor = line_end

    if cursor < len(caption):
        line = caption[cursor:]
        if not _CAPTION_LINK_OR_USERNAME.search(line):
            output_parts.append(line)
            kept_ranges.append((cursor, len(caption), output_length16))

    cleaned_entities = []
    for entity in entities or []:
        start16 = getattr(entity, 'offset', 0)
        end16 = start16 + getattr(entity, 'length', 0)
        start = max(0, bisect_left(utf16_boundaries, start16))
        end = min(len(caption), bisect_left(utf16_boundaries, end16))
        if start >= end:
            continue
        for range_start, range_end, output_offset16 in kept_ranges:
            overlap_start = max(start, range_start)
            overlap_end = min(end, range_end)
            if overlap_start >= overlap_end:
                continue
            clipped = copy(entity)
            clipped.offset = output_offset16 + (utf16_boundaries[overlap_start] - utf16_boundaries[range_start])
            clipped.length = utf16_boundaries[overlap_end] - utf16_boundaries[overlap_start]
            cleaned_entities.append(clipped)
    return ''.join(output_parts), cleaned_entities

def _append_saved_caption_html(original_caption, original_entities, saved_caption):
    clean_caption, clean_entities = _remove_linked_caption_lines(original_caption, original_entities)
    original_html = _caption_as_html(clean_caption, clean_entities).rstrip()
    if not saved_caption:
        return original_html
    return f"{original_html}\n\n{saved_caption}" if original_html else saved_caption


def _combined_caption_html(original_caption, original_entities, saved_caption):
    saved_text = _caption_visible_text(saved_caption)
    if saved_text and (original_caption or '').endswith(saved_text):
        return _replace_saved_caption_suffix(original_caption, original_entities, saved_text, saved_caption)
    return _append_saved_caption_html(original_caption, original_entities, saved_caption)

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

def _strip_html_tags(text):
    """Strip HTML tags to produce clean plain text when Telegram HTML entity parsing fails."""
    if not text:
        return ""
    return re.sub(r'<[^>]+>', '', text)


def _is_html_entity_error(error):
    """Detect if Telegram rejected the message due to invalid/unclosed HTML formatting."""
    err_text = str(error).lower()
    return any(p in err_text for p in ("can't parse entities", "cant parse entities", "entity", "character_set", "bad tag"))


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
        print(f"[group-media-caption] couldn't verify bot delete permission chat={chat_id}: {e}", flush=True)
        # On transient network or flood errors, do not block reposting if previously authorized
        if cached and cached[1]:
            return True
        # If no cache exists, assume authorized to avoid false-negative rejection during bulk sends
        return True

    with _group_admin_status_lock:
        if can_delete:
            _bot_delete_permission_cache[chat_id] = (now + 300, True)
        else:
            # Do NOT cache False for long; an admin may promote the bot or update permissions
            _bot_delete_permission_cache.pop(chat_id, None)
    return can_delete


def _has_pending_album_batches(chat_id):
    """Check if any album is currently settling in this chat."""
    with _group_media_album_lock:
        return any(key[0] == chat_id for key in _group_media_album_batches)


def _send_single_media_to_telegram(
    chat_id, message, kind, file_id, caption_text, parse_mode='HTML', use_cover=True, use_spoiler=True, links=()
):
    """Send one piece of media using its dedicated Bot API method with adaptive parameter fallbacks."""
    send_method = {
        'photo': bot.send_photo,
        'video': bot.send_video,
        'document': bot.send_document,
        'audio': bot.send_audio,
        'animation': bot.send_animation,
        'voice': bot.send_voice,
    }.get(kind)
    if not send_method:
        raise ValueError(f"unsupported media kind: {kind}")

    kwargs = {
        "protect_content": bool(protected_content_getter(chat_id)),
    }
    if caption_text:
        kwargs['caption'] = caption_text
        if parse_mode:
            kwargs['parse_mode'] = parse_mode
    if links:
        kwargs['reply_markup'] = link_keyboard(links)

    spoiler_enabled = bool(spoiler_effect_getter(chat_id))
    if use_spoiler and spoiler_enabled and kind in ('photo', 'video', 'animation'):
        kwargs['has_spoiler'] = True

    if kind == 'video' and use_cover:
        cover = _get_video_cover(message)
        if cover:
            kwargs['cover'] = cover

    if kind == 'video':
        video_info = getattr(message, 'video', None)
        for attribute in ('duration', 'width', 'height'):
            value = getattr(video_info, attribute, None)
            if value is not None:
                kwargs[attribute] = value

    thread_id = getattr(message, 'message_thread_id', None)
    if thread_id is not None:
        kwargs['message_thread_id'] = thread_id

    replied_message = getattr(message, 'reply_to_message', None)
    if replied_message is not None:
        kwargs['reply_to_message_id'] = replied_message.message_id
        kwargs['allow_sending_without_reply'] = True

    _wait_for_group_repost_slot(chat_id)
    sender = send_method
    cover = kwargs.get('cover')
    if isinstance(cover, telebot.types.InputFile):
        def sender(*args, **send_kwargs):
            cover.file.seek(0)
            return send_method(*args, **send_kwargs)
    return _send_with_flood_retry(chat_id, sender, chat_id, file_id, **kwargs)


def _process_single_media_with_retries(chat_id, message, saved_caption):
    """
    Verify and repost a single media item.
    Retries up to GROUP_REPOST_CAPTION_RETRIES (3 times) on error.
    While retrying, blocks other items in this chat to preserve sequence and avoid skipping.
    Adapts parameters (HTML fallback to plain text, dropping rejected covers/spoilers)
    so formatting glitches never cause media to be rejected.
    """
    kind, file_id = _get_group_media_file(message)
    if not kind or not file_id:
        print(f"[group-media-caption] skipped unsupported single media chat={chat_id} message={message.message_id}", flush=True)
        return False

    caption_html = _combined_caption_html(
        message.caption,
        getattr(message, 'caption_entities', None),
        saved_caption,
    )
    _, links = split_caption_links(caption_html)
    caption_to_send = telegram_caption_html(caption_html)
    if len(_caption_visible_text(caption_html)) > 1024:
        print(
            f"[group-media-caption] skipped chat={chat_id} message={message.message_id}: "
            f"combined caption exceeds 1024 characters",
            flush=True,
        )
        try:
            bot.reply_to(message, "⚠️ The combined caption is too long for Telegram, so I left the original media unchanged.")
        except Exception as reply_err:
            print(f"[group-media-caption] couldn't notify sender chat={chat_id}: {reply_err}", flush=True)
        return False

    last_error = None
    parse_mode = 'HTML'
    use_cover = True
    use_spoiler = True
    use_rich_caption = bool(rich_caption_mode_getter(chat_id))

    for attempt in range(1, GROUP_REPOST_CAPTION_RETRIES + 1):
        try:
            if attempt > 1:
                print(
                    f"[group-media-caption] retrying single media chat={chat_id} "
                    f"message={message.message_id} kind={kind} attempt={attempt}/{GROUP_REPOST_CAPTION_RETRIES}...",
                    flush=True,
                )
                time.sleep(GROUP_REPOST_CAPTION_RETRY_DELAY)

            if use_rich_caption:
                replacement = _send_rich_media(chat_id, message, kind, file_id, caption_html, links)
            else:
                replacement = _send_single_media_to_telegram(
                    chat_id, message, kind, file_id, caption_to_send,
                    parse_mode=parse_mode, use_cover=use_cover, use_spoiler=use_spoiler,
                )
            _keep_replacement_message(chat_id, replacement)
            last_error = None
            break
        except Exception as e:
            last_error = e
            err_str = str(e).lower()
            print(
                f"[group-media-caption] single media send attempt {attempt} failed "
                f"chat={chat_id} message={message.message_id} kind={kind}: {e}",
                flush=True,
            )
            # Fall back to standard media captions if Rich Messages are unavailable.
            if use_rich_caption:
                use_rich_caption = False
                parse_mode = 'HTML'
                print(
                    f"[group-media-caption] falling back to standard caption chat={chat_id} "
                    f"message={message.message_id} after Rich Message failure: {e}",
                    flush=True,
                )
            # Keep links as ordinary inline caption links if standard sending reports a markup error.
            elif links and any(term in err_str for term in ('button_url_invalid', 'reply_markup_invalid', 'buttons are invalid')):
                caption_to_send = telegram_caption_html(caption_html)
                parse_mode = 'HTML'
                links = []
            elif _is_html_entity_error(e):
                # If Telegram couldn't parse the HTML tags, strip tags and send as clean plain text
                print(f"[group-media-caption] HTML parse failed; falling back to plain text for message={message.message_id}", flush=True)
                caption_to_send = _strip_html_tags(caption_to_send)
                parse_mode = None
            if "cover" in err_str:
                # If Telegram rejected the video cover, drop it on the next attempt.
                use_cover = False
            if "spoiler" in err_str:
                # If spoiler caused an error, drop spoiler
                use_spoiler = False

    if last_error is not None:
        print(
            f"[group-media-caption] all {GROUP_REPOST_CAPTION_RETRIES} attempts failed "
            f"chat={chat_id} message={message.message_id} kind={kind}: {last_error}",
            flush=True,
        )
        try:
            bot.reply_to(
                message,
                f"⚠️ I couldn't repost this media with caption after {GROUP_REPOST_CAPTION_RETRIES} attempts. Original media kept.",
            )
        except Exception as reply_err:
            print(f"[group-media-caption] couldn't notify sender chat={chat_id}: {reply_err}", flush=True)
        return False

    # Delete source only after replacement successfully sent
    try:
        bot.delete_message(chat_id, message.message_id)
    except Exception as delete_error:
        print(
            f"[group-media-caption] replacement sent but couldn't delete source "
            f"chat={chat_id} message={message.message_id}: {delete_error}",
            flush=True,
        )
    print(f"[group-media-caption] reposted single {kind} chat={chat_id} message={message.message_id}", flush=True)
    return True


def _repost_group_media(messages):
    """
    Process incoming group media unit (single media or album).
    Always follows strictly the sequence sent by the admin (ascending message_id).
    Verifies every media item accurately: single items use dedicated send methods;
    albums use send_media_group with caption strictly on the first item only.
    Failed or unsupported album sends leave the original messages intact so an album is never split.
    """
    messages = sorted(messages, key=lambda item: item.message_id)
    if not messages:
        return
    chat_id = messages[0].chat.id
    append_caption = bool(caption_append_enabled_getter(chat_id))
    saved_caption = caption_getter() if append_caption else ''
    if append_caption and not saved_caption:
        print(f"[group-media-caption] skipped chat={chat_id}: no saved caption is configured", flush=True)
        try:
            bot.reply_to(messages[0], "ℹ️ No saved media caption is set yet. A configured bot admin must set one with /setmediacaption in a private chat.")
        except Exception as reply_error:
            print(f"[group-media-caption] couldn't notify sender chat={chat_id}: {reply_error}", flush=True)
        return

    _, saved_links = split_caption_links(saved_caption)
    source_has_removable_lines = any(_source_caption_has_link_or_username_line(msg) for msg in messages)
    if _caption_already_present(messages, saved_caption) and not saved_links and not source_has_removable_lines:
        print(f"[group-media-caption] already present chat={chat_id} messages={len(messages)}; leaving source unchanged", flush=True)
        return

    if not _bot_can_delete_group_messages(chat_id):
        print(f"[group-media-caption] skipped chat={chat_id}: bot needs Delete Messages permission to replace the source", flush=True)
        try:
            bot.reply_to(
                messages[0],
                "⚠️ I couldn't replace this media. Please grant me the Telegram admin permission to delete messages, then try again.",
            )
        except Exception as reply_error:
            print(f"[group-media-caption] couldn't notify sender chat={chat_id}: {reply_error}", flush=True)
        return

    # --- VERIFY: If exactly 1 message, it is strictly a single media ---
    if len(messages) == 1:
        if getattr(messages[0], 'media_group_id', None):
            print(
                f"[group-media-caption] album chat={chat_id} settled with one item; "
                "leaving source unchanged to avoid splitting an incomplete album",
                flush=True,
            )
            return
        _process_single_media_with_retries(chat_id, messages[0], saved_caption)
        return

    # --- VERIFY: Multiple messages (album) ---
    album_protected = bool(protected_content_getter(chat_id))
    album_spoiler = bool(spoiler_effect_getter(chat_id))
    album_thread_id = getattr(messages[0], 'message_thread_id', None)

    # Find the original caption from whichever message in the album holds it
    original_caption = None
    original_entities = None
    for msg in messages:
        if getattr(msg, 'caption', None):
            original_caption = msg.caption
            original_entities = getattr(msg, 'caption_entities', None)
            break

    if original_caption and _caption_already_present([msg for msg in messages if msg.caption], saved_caption):
        album_caption = _replace_saved_caption_suffix(
            original_caption,
            original_entities,
            _caption_visible_text(saved_caption),
            saved_caption,
        )
    else:
        album_caption = _append_saved_caption_html(original_caption, original_entities, saved_caption)

    album_display_caption, album_links = split_caption_links(album_caption)
    use_rich_caption = bool(rich_caption_mode_getter(chat_id))
    if len(_caption_visible_text(album_caption)) > 1024:
        print(f"[group-media-caption] skipped album chat={chat_id}: caption exceeds 1024 characters", flush=True)
        try:
            bot.reply_to(messages[0], "⚠️ An album caption is too long for Telegram, so I left the original album unchanged.")
        except Exception as reply_err:
            print(f"[group-media-caption] couldn't notify sender chat={chat_id}: {reply_err}", flush=True)
        return

    # Telegram limits albums to 10 items. Keep every chunk album-shaped and in
    # source order, including when the source group contains more than 10 items.
    chunk_size = 10
    chunks = [messages[i:i + chunk_size] for i in range(0, len(messages), chunk_size)]
    if len(messages) > 10 and len(chunks[-1]) == 1:
        chunks[-1].insert(0, chunks[-2].pop())

    for chunk_idx, chunk in enumerate(chunks):
        # Source albums must never be reposted as individual messages.
        if len(chunk) == 1:
            print(
                f"[group-media-caption] refusing to split source album chat={chat_id}: "
                "a Telegram album chunk must contain at least 2 items",
                flush=True,
            )
            continue

        media_items = []
        can_form_album = True
        kinds = set()

        for item_idx, item in enumerate(chunk):
            kind, file_id = _get_group_media_file(item)
            if not file_id or not kind:
                can_form_album = False
                break
            kinds.add(kind)

            # In Telegram Bot API sendMediaGroup:
            # ONLY the very first item (chunk_idx == 0 and item_idx == 0) receives the caption!
            # Applying caption to subsequent items causes Telegram to reject the entire media group.
            if chunk_idx == 0 and item_idx == 0:
                item_caption = telegram_caption_html(album_caption)
                item_parse_mode = 'HTML'
            else:
                item_caption = None
                item_parse_mode = None

            if kind == 'photo':
                media = InputMediaPhoto(file_id, caption=item_caption, parse_mode=item_parse_mode, has_spoiler=album_spoiler)
            elif kind == 'video':
                cover = _get_video_cover(item)
                media = InputMediaVideo(
                    file_id,
                    caption=item_caption,
                    parse_mode=item_parse_mode,
                    has_spoiler=album_spoiler,
                    cover=cover,
                )
            elif kind == 'audio':
                media = InputMediaAudio(file_id, caption=item_caption, parse_mode=item_parse_mode)
            else:
                media = InputMediaDocument(file_id, caption=item_caption, parse_mode=item_parse_mode)
            media_items.append(media)

        # Telegram albums can only mix photos + videos; audio or documents cannot be mixed with photo/video
        incompatible_mix = ('audio' in kinds or 'document' in kinds or 'animation' in kinds) and len(kinds) > 1
        if not can_form_album or incompatible_mix or len(media_items) < 2:
            print(
                f"[group-media-caption] chunk cannot form a Telegram album kinds={kinds} "
                f"chat={chat_id}; leaving source album intact",
                flush=True,
            )
            continue

        kwargs = {'protect_content': album_protected}
        if album_thread_id is not None:
            kwargs['message_thread_id'] = album_thread_id
        replied_message = getattr(chunk[0], 'reply_to_message', None)
        if replied_message is not None:
            kwargs['reply_to_message_id'] = replied_message.message_id
            kwargs['allow_sending_without_reply'] = True

        if chunk_idx == 0 and use_rich_caption:
            try:
                replacement = _send_rich_album(
                    chat_id, chunk, album_caption, album_links, album_protected, album_spoiler,
                )
                _keep_replacement_message(chat_id, replacement)
                for message in chunk:
                    try:
                        bot.delete_message(chat_id, message.message_id)
                    except Exception as delete_error:
                        print(
                            f"[group-media-caption] rich album sent but couldn't delete source "
                            f"chat={chat_id} message={message.message_id}: {delete_error}",
                            flush=True,
                        )
                print(f"[group-media-caption] reposted rich album chat={chat_id} items={len(chunk)}", flush=True)
                continue
            except Exception as error:
                print(
                    f"[group-media-caption] rich album send failed chat={chat_id}: {error}; "
                    "trying regular album delivery with links left in the caption",
                    flush=True,
                )

        album_sent = False
        replacements = None
        last_error = None

        for attempt in range(1, GROUP_REPOST_CAPTION_RETRIES + 1):
            try:
                if attempt > 1:
                    print(
                        f"[group-media-caption] retrying album send chat={chat_id} "
                        f"attempt={attempt}/{GROUP_REPOST_CAPTION_RETRIES}...",
                        flush=True,
                    )
                    time.sleep(GROUP_REPOST_CAPTION_RETRY_DELAY)
                _wait_for_group_repost_slot(chat_id)
                send_album = bot.send_media_group
                if any(
                    isinstance(getattr(media_item, 'cover', None), telebot.types.InputFile)
                    for media_item in media_items
                ):
                    send_album = _send_media_group_with_cover_uploads
                replacements = _send_with_flood_retry(
                    chat_id, send_album, chat_id, media_items, **kwargs
                )
                album_sent = True
                last_error = None
                break
            except Exception as e:
                last_error = e
                print(
                    f"[group-media-caption] send_media_group attempt {attempt} failed chat={chat_id}: {e}",
                    flush=True,
                )
                if 'cover' in str(e).lower():
                    # Older Bot API servers may reject video covers in albums.
                    # Retry the full album without cover metadata before giving up.
                    for media_item in media_items:
                        if isinstance(media_item, InputMediaVideo):
                            media_item.cover = None
                if _is_html_entity_error(e) and media_items:
                    # Strip HTML on next attempt if HTML entities failed
                    media_items[0].caption = _strip_html_tags(media_items[0].caption)
                    media_items[0].parse_mode = None

        if album_sent and replacements:
            for index, replacement in enumerate(replacements):
                _keep_replacement_message(chat_id, replacement, react=(index == 0))
            for message in chunk:
                try:
                    bot.delete_message(chat_id, message.message_id)
                except Exception as delete_error:
                    print(
                        f"[group-media-caption] replacement album sent but couldn't delete source "
                        f"chat={chat_id} message={message.message_id}: {delete_error}",
                        flush=True,
                    )
            print(f"[group-media-caption] reposted album chunk chat={chat_id} items={len(chunk)}", flush=True)
            continue

        # Never split a source album into individual messages. Keeping the source
        # intact lets an admin retry after the underlying API error is resolved.
        print(
            f"[group-media-caption] send_media_group failed for album chunk chat={chat_id} ({last_error}); "
            "leaving the source album intact",
            flush=True,
        )


def _drain_group_media_repost_queue(chat_id):
    """
    Worker loop that drains the ready media units for a chat in strict order.
    Processes one unit at a time to guarantee no messages jump the queue.
    """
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

        # Sending an album is not idempotent, so never retry the whole unit after
        # an unexpected post-send error. The send path handles Telegram retries.
        try:
            _repost_group_media(unit)
        except Exception as error:
            print(
                f"[group-media-caption] queued repost error chat={chat_id} "
                f"messages={','.join(str(item.message_id) for item in unit)}: {error}",
                flush=True,
            )


def _flush_group_media_repost_batch(chat_id):
    """
    Flush accumulated media units into the ready queue, sorted strictly by admin message_id.
    If an album is still settling in this chat, delays flushing so messages are not split or reordered.
    """
    start_worker = False
    with _group_media_repost_queue_lock:
        state = _group_media_repost_queues.get(chat_id)
        if not state:
            return

        # If any album batch is still accumulating messages in this chat, delay flush
        # so all album items arrive and the full batch can be sorted in strict order.
        if _has_pending_album_batches(chat_id):
            old_timer = state.get('timer')
            if old_timer:
                old_timer.cancel()
            timer = Timer(0.5, _flush_group_media_repost_batch, args=(chat_id,))
            timer.daemon = True
            state['timer'] = timer
            timer.start()
            return

        state['timer'] = None
        if state['pending_units']:
            state['ready_units'].extend(state['pending_units'])
            state['pending_units'] = []

        # STRICT SEQUENCE: Sort ready_units by the lowest message_id in each unit
        # so messages strictly follow the sequence sent by the admin.
        state['ready_units'].sort(key=lambda unit: min(item.message_id for item in unit))

        if state['ready_units'] and not state['worker_active']:
            state['worker_active'] = True
            start_worker = True

    if start_worker:
        worker = Thread(target=_drain_group_media_repost_queue, args=(chat_id,), daemon=True)
        worker.start()


def _queue_group_media_repost(messages):
    """Queue a media unit (single media or album) for reposting."""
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


def _flush_group_media_album(album_key, generation=None):
    """
    Timer callback when an album batch finishes settling.
    Accurately verifies if it was a true album or a single media item.
    """
    with _group_media_album_lock:
        batch = _group_media_album_batches.get(album_key)
        if not batch or (generation is not None and batch.get('generation') != generation):
            return
        _group_media_album_batches.pop(album_key, None)
        timer = batch.get('timer')
        if timer:
            timer.cancel()
        messages = batch['messages']
        previous = _group_media_completed_albums.get(album_key)
        previous_ids = previous['message_ids'] if previous else set()
        previous_count = previous['item_count'] if previous else 0
        message_ids = previous_ids | {item.message_id for item in messages}
        _group_media_completed_albums[album_key] = {
            'message_ids': message_ids,
            'item_count': min(10, previous_count + len(messages)),
            'completed_at': time.monotonic(),
        }
    if not batch or not batch.get('messages'):
        return

    # If only 1 message arrived with this media_group_id, verify it as a single media!
    if len(messages) == 1:
        print(
            f"[group-media-caption] album batch settled to 1 item; "
            f"verified as single media chat={album_key[0]} message={messages[0].message_id}",
            flush=True,
        )
    else:
        print(
            f"[group-media-caption] album batch settled with {len(messages)} items "
            f"chat={album_key[0]} album={album_key[1]}",
            flush=True,
        )

    _queue_group_media_repost(messages)


def handle_configured_admin_group_media(message):
    print(
        f"[group-media-caption] received group media chat={message.chat.id} "
        f"sender={message.from_user.id if message.from_user else '?'} "
        f"message={message.message_id} album={getattr(message, 'media_group_id', None) or '-'}",
        flush=True,
    )
    media_group_id = getattr(message, 'media_group_id', None)
    if not media_group_id:
        # Standalone single media (no media_group_id)
        _queue_group_media_repost([message])
        return

    # Message has media_group_id: accumulate with settle timer to collect true albums
    album_key = (message.chat.id, str(media_group_id))
    flush_full_album = False
    with _group_media_album_lock:
        now = time.monotonic()
        expired = [
            key for key, value in _group_media_completed_albums.items()
            if now - value['completed_at'] > 3600
        ]
        for key in expired:
            _group_media_completed_albums.pop(key, None)
        completed = _group_media_completed_albums.get(album_key)
        if completed and message.message_id in completed['message_ids']:
            print(
                f"[group-media-caption] ignored duplicate album update chat={message.chat.id} "
                f"album={media_group_id} message={message.message_id}",
                flush=True,
            )
            return
        if completed and completed['item_count'] >= 10:
            print(
                f"[group-media-caption] ignored late update for completed 10-item album "
                f"chat={message.chat.id} album={media_group_id} message={message.message_id}",
                flush=True,
            )
            return
        batch = _group_media_album_batches.setdefault(
            album_key, {"messages": [], "timer": None, "generation": 0},
        )
        if all(item.message_id != message.message_id for item in batch['messages']):
            batch['messages'].append(message)
        batch['generation'] += 1
        generation = batch['generation']
        flush_full_album = len(batch['messages']) >= 10
        old_timer = batch.get('timer')
        if old_timer:
            old_timer.cancel()
        timer = Timer(
            GROUP_MEDIA_ALBUM_SETTLE_SECONDS,
            _flush_group_media_album,
            args=(album_key, generation),
        )
        timer.daemon = True
        batch['timer'] = timer
        timer.start()

    if flush_full_album:
        _flush_group_media_album(album_key, generation)

    # Also extend the chat's repost batch timer so single and album media stay in sync
    with _group_media_repost_queue_lock:
        state = _group_media_repost_queues.get(message.chat.id)
        if state and state.get('timer') and not flush_full_album:
            state['timer'].cancel()
            timer = Timer(GROUP_MEDIA_REPOST_SETTLE_SECONDS + GROUP_MEDIA_ALBUM_SETTLE_SECONDS, _flush_group_media_repost_batch, args=(message.chat.id,))
            timer.daemon = True
            state['timer'] = timer
            timer.start()
