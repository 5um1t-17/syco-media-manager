import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import group_media_caption as media
from telebot import types


def photo(message_id, group_id=None):
    return SimpleNamespace(
        message_id=message_id, media_group_id=group_id, caption=None, caption_entities=None,
        photo=[SimpleNamespace(file_id=f'file-{message_id}')], chat=SimpleNamespace(id=-123),
    )


def video(message_id, group_id=None):
    return SimpleNamespace(
        message_id=message_id, media_group_id=group_id, caption=None, caption_entities=None,
        video=SimpleNamespace(
            file_id=f'video-{message_id}', duration=91, width=1920, height=1080,
        ),
        chat=SimpleNamespace(id=-123), message_thread_id=None, reply_to_message=None,
    )


class MediaLinksTests(unittest.TestCase):
    def setUp(self):
        with media._button_style_lock:
            media._last_button_style_by_chat.clear()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.bot = MagicMock()
        self.stack.enter_context(patch.object(media, 'bot', self.bot))
        self.stack.enter_context(patch.object(media, '_wait_for_group_repost_slot'))
        self.stack.enter_context(patch.object(media, '_keep_replacement_message'))
        self.stack.enter_context(patch.object(media, '_bot_can_delete_group_messages', return_value=True))
        self.stack.enter_context(patch.object(media, 'protected_content_getter', return_value=True))
        self.stack.enter_context(patch.object(media, 'spoiler_effect_getter', return_value=True))
        self.stack.enter_context(patch.object(media, 'caption_getter', return_value='News\n<a href="https://example.com">💬 Contact</a>'))
        self.stack.enter_context(patch.object(media, 'album_link_message_getter', return_value=None))
        self.save_album_reply = self.stack.enter_context(patch.object(media, 'album_link_message_setter'))

    def rich_payload(self):
        return self.bot.send_rich_message.call_args.args[1].to_dict()

    def rich_caption_buttons(self, payload, block_index=1):
        block = payload['blocks'][block_index]
        caption = block.get('caption', {}).get('text') or block.get('text', [])
        return [item['button'] for item in caption
                if isinstance(item, dict) and item.get('type') == 'button']

    def rich_caption_text(self, payload, block_index=1):
        return payload['blocks'][block_index]['text']

    def test_plain_caption_uses_regular_white_text_paragraph(self):
        self.bot.send_rich_message.return_value = photo(20)
        media._send_rich_media(-123, photo(10), 'photo', 'file-10', 'Plain caption', [])
        payload = self.rich_payload()
        self.assertNotIn('caption', payload['blocks'][0])
        self.assertEqual(payload['blocks'][1], {'type': 'paragraph', 'text': ['Plain caption']})

    def test_single_photo_gets_rich_button_and_remaining_caption(self):
        self.bot.send_rich_message.return_value = photo(20)
        self.assertTrue(media._process_single_media_with_retries(-123, photo(10), media.caption_getter()))
        payload = self.rich_payload()
        self.assertEqual(payload['blocks'][0]['type'], 'photo')
        self.assertTrue(self.rich_caption_text(payload)[0].startswith('News'))
        button = self.rich_caption_buttons(payload)[0]
        self.assertEqual(button['url'], 'https://example.com')
        self.assertEqual(button['style'], 'success')
        self.assertIn('𝐶𝑜𝑛𝑡𝑎𝑐𝑡', button['text'])
        self.bot.delete_message.assert_called_once_with(-123, 10)

    def test_styled_links_reach_rich_message_buttons(self):
        self.bot.send_rich_message.return_value = photo(20)
        caption = '<a href="https://example.com" style="danger">Report</a>'
        self.assertTrue(media._process_single_media_with_retries(-123, photo(10), caption))
        button = self.rich_caption_buttons(self.rich_payload())[0]
        self.assertEqual(button, {
            'text': '\U0001d445\U0001d452\U0001d45d\U0001d45c\U0001d45f\U0001d461',
            'style': 'success', 'url': 'https://example.com',
        })

    def test_button_style_alternates_for_each_successful_post(self):
        self.bot.send_rich_message.return_value = photo(20)
        caption = '<a href="https://example.com" style="danger">Contact</a>'
        links = media.split_caption_links(caption)[1]
        observed_styles = []
        media._send_rich_media(-123, photo(10), 'photo', 'file-10', caption, links)
        observed_styles.append(self.rich_caption_buttons(self.rich_payload())[0]['style'])
        for message_id in (11, 12, 13):
            media._send_rich_media(-123, photo(message_id), 'photo', f'file-{message_id}', caption, links)
            observed_styles.append(self.rich_caption_buttons(self.rich_payload())[0]['style'])

        self.assertEqual(observed_styles, ['success', 'danger', 'primary', 'success'])

    def test_button_style_continues_from_saved_chat_state(self):
        self.bot.send_rich_message.return_value = photo(20)
        style_getter = self.stack.enter_context(patch.object(media, 'caption_button_style_getter', return_value='danger'))
        style_setter = self.stack.enter_context(patch.object(media, 'caption_button_style_setter'))
        caption = '<a href="https://example.com">Contact</a>'
        links = media.split_caption_links(caption)[1]

        media._send_rich_media(-123, photo(10), 'photo', 'file-10', caption, links)

        payload = self.rich_payload()
        self.assertEqual(self.rich_caption_buttons(payload)[0]['style'], 'primary')
        style_getter.assert_called_once_with(-123)
        style_setter.assert_called_once_with(-123, 'primary')

    def test_rich_video_receives_source_duration_and_dimensions(self):
        self.bot.send_rich_message.return_value = photo(20)
        source = SimpleNamespace(
            message_id=10,
            media_group_id=None,
            caption=None,
            caption_entities=None,
            video=SimpleNamespace(file_id='video-file', duration=91, width=1920, height=1080),
            chat=SimpleNamespace(id=-123),
        )
        media._send_rich_media(-123, source, 'video', 'video-file', 'Caption', [])
        sent_video = self.rich_payload()['blocks'][0]['video']
        self.assertEqual(sent_video['duration'], 91)
        self.assertEqual(sent_video['width'], 1920)
        self.assertEqual(sent_video['height'], 1080)

    def test_linked_video_uses_standard_video_message_with_metadata(self):
        self.bot.send_video.return_value = SimpleNamespace(message_id=20)
        source = SimpleNamespace(
            message_id=10,
            media_group_id=None,
            caption=None,
            caption_entities=None,
            message_thread_id=None,
            reply_to_message=None,
            video=SimpleNamespace(file_id='video-file', duration=91, width=1920, height=1080),
            chat=SimpleNamespace(id=-123),
        )

        self.assertTrue(media._process_single_media_with_retries(-123, source, media.caption_getter()))

        args, kwargs = self.bot.send_video.call_args
        self.assertEqual(args[1], 'video-file')
        self.assertEqual((kwargs['duration'], kwargs['width'], kwargs['height']), (91, 1920, 1080))
        self.assertEqual(kwargs['reply_markup'].keyboard[0][0].style, 'success')
        self.bot.send_rich_message.assert_not_called()

    def test_linked_video_album_uses_standard_media_group_with_buttons(self):
        self.bot.send_media_group.return_value = [
            SimpleNamespace(message_id=30), SimpleNamespace(message_id=31),
        ]
        media._repost_group_media([video(10, 'video-album'), video(11, 'video-album')])

        media_items = self.bot.send_media_group.call_args.args[1]
        self.assertEqual((media_items[0].duration, media_items[0].width, media_items[0].height), (91, 1920, 1080))
        markup = self.bot.edit_message_reply_markup.call_args.kwargs['reply_markup']
        self.assertEqual(markup.keyboard[0][0].style, 'success')
        self.bot.send_rich_message.assert_not_called()

    def test_italic_by_caption_keeps_button_inline_after_by(self):
        self.bot.send_rich_message.return_value = photo(20)
        caption = "<i>By:<a href='https://t.me/sxit4n'>Sxit4nn</a></i>"
        self.assertTrue(media._process_single_media_with_retries(-123, photo(10), caption))
        payload = self.rich_payload()
        self.assertEqual(len(payload['blocks']), 2)
        italic = self.rich_caption_text(payload)[0]
        self.assertEqual(italic['type'], 'italic')
        self.assertEqual(italic['text'][0], 'By:')
        button = italic['text'][1]['button']
        self.assertEqual(button['url'], 'https://t.me/sxit4n')
        self.assertEqual(button['style'], 'success')

    def test_album_buttons_are_embedded_in_the_rich_message(self):
        self.bot.send_rich_message.return_value = photo(20)
        media._repost_group_media([photo(10, 'old-album'), photo(11, 'old-album')])
        payload = self.rich_payload()
        self.assertEqual(payload['blocks'][0]['type'], 'collage')
        self.assertTrue(self.rich_caption_text(payload, 1)[0].startswith('News'))
        self.assertEqual(self.rich_caption_buttons(payload, 1)[0]['url'], 'https://example.com')
        self.assertEqual(self.bot.delete_message.call_count, 2)

    def test_album_style_is_applied_inside_rich_message(self):
        media.caption_getter.return_value = '<a href="https://example.com" style="danger">Report</a>'
        self.bot.send_rich_message.return_value = photo(20)
        media._repost_group_media([photo(10, 'old-album'), photo(11, 'old-album')])
        payload = self.rich_payload()
        self.assertEqual(payload['blocks'][0]['type'], 'collage')
        button = self.rich_caption_buttons(payload, 1)[0]
        self.assertEqual(button['style'], 'success')
        self.assertEqual(button['text'],
                         '\U0001d445\U0001d452\U0001d45d\U0001d45c\U0001d45f\U0001d461')

    def test_rich_album_failure_falls_back_with_caption_links(self):
        self.bot.send_rich_message.side_effect = RuntimeError('Rich Message unavailable')
        self.bot.send_media_group.return_value = [photo(20, 'new-album'), photo(21, 'new-album')]
        media._repost_group_media([photo(10, 'old-album'), photo(11, 'old-album')])
        sent_media = self.bot.send_media_group.call_args.args[1]
        self.assertIn('href="https://example.com"', sent_media[0].caption)
        self.assertEqual(self.bot.delete_message.call_count, 2)

    def test_telegram_text_links_and_existing_url_buttons_are_preserved(self):
        source = photo(10)
        source.caption = 'Read me'
        source.caption_entities = [types.MessageEntity('text_link', 0, 7, url='https://example.org')]
        self.bot.send_rich_message.return_value = photo(20)
        self.assertTrue(media._process_single_media_with_retries(-123, source, media.caption_getter()))
        payload = self.rich_payload()
        button_urls = [button['url'] for button in self.rich_caption_buttons(payload)]
        self.assertEqual(button_urls, ['https://example.org', 'https://example.com'])
        source.reply_markup = types.InlineKeyboardMarkup.de_json({
            'inline_keyboard': [[{'text': 'Existing', 'url': 'https://example.net'}]],
        })
        self.assertEqual(media._message_url_buttons(source), [('Existing', 'https://example.net', 'success')])

    def test_resend_uses_rich_message_buttons_without_duplicating_saved_caption(self):
        source = photo(10)
        source.caption = 'News'
        source.content_type = 'photo'
        source.reply_markup = None
        self.bot.send_rich_message.return_value = photo(20)
        media._send_unprotected_copy(-123, source)
        payload = self.rich_payload()
        self.assertTrue(self.rich_caption_text(payload)[0].startswith('News'))
        buttons = payload['blocks'][2]['buttons']
        self.assertTrue(buttons[0]['text'].startswith('💬 '))

    def test_rich_message_caption_edit_keeps_media_and_uses_rich_buttons(self):
        source = SimpleNamespace(
            rich_message=types.RichMessage(blocks=[types.RichBlockPhoto(
                photo=[types.PhotoSize('file-10', 'unique-10', 640, 480)],
                caption=types.RichBlockCaption(text='Old'),
            )]),
        )
        media._edit_caption_with_links(
            -123, 10, 'New\n<a href="https://example.org" style="danger">Report</a>',
            source_message=source,
        )
        edited = self.bot.edit_message_text.call_args.kwargs['rich_message'].to_dict()
        self.assertEqual(edited['blocks'][0]['photo']['media'], 'file-10')
        self.assertEqual(edited['blocks'][1]['text'][0], 'New\n')
        self.assertEqual(self.rich_caption_buttons(edited, 1)[0]['style'], 'danger')

    def test_rich_message_resend_keeps_its_link_buttons(self):
        source = SimpleNamespace(
            message_id=10, chat=SimpleNamespace(id=-123), content_type='photo',
            media_group_id=None, message_thread_id=None, reply_markup=None,
            rich_message=types.RichMessage(blocks=[
                types.RichBlockPhoto(
                    photo=[types.PhotoSize('file-10', 'unique-10', 640, 480)],
                    caption=types.RichBlockCaption(text='News'),
                ),
                types.RichBlockButtons(buttons=[types.RichMessageButton(
                    text='Custom', url='https://example.org', style='danger',
                )]),
            ]),
        )
        self.bot.send_rich_message.return_value = photo(20)
        media._send_unprotected_copy(-123, source)
        payload = self.rich_payload()
        self.assertEqual(payload['blocks'][0]['photo']['media'], 'file-10')
        self.assertTrue(self.rich_caption_text(payload)[0].startswith('News'))
        buttons = payload['blocks'][2]['buttons']
        self.assertEqual(buttons[0]['style'], 'success')
        self.assertEqual(buttons[0]['text'], '\U0001d436\U0001d462\U0001d460\U0001d461\U0001d45c\U0001d45a')
        self.assertEqual(buttons[-1]['url'], 'https://example.com')

    def test_legacy_caption_edits_still_use_url_keyboards(self):
        media._edit_caption_with_links(-123, 10, 'New\n<a href="https://example.com">Contact</a>')
        args, kwargs = self.bot.edit_message_caption.call_args
        self.assertEqual(args[0], 'New')
        self.assertEqual(kwargs['reply_markup'].keyboard[0][0].text, 'Contact')
        media._edit_caption_with_links(-123, 10, 'Plain')
        self.assertIsNone(self.bot.edit_message_caption.call_args.kwargs['reply_markup'])


if __name__ == '__main__':
    unittest.main()
