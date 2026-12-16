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


class MediaLinksTests(unittest.TestCase):
    def setUp(self):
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

    def test_single_photo_gets_button_and_remaining_caption(self):
        self.bot.send_photo.return_value = photo(20)
        self.assertTrue(media._process_single_media_with_retries(-123, photo(10), media.caption_getter()))
        kwargs = self.bot.send_photo.call_args.kwargs
        self.assertEqual(kwargs['caption'], 'News')
        self.assertEqual(kwargs['reply_markup'].keyboard[0][0].url, 'https://example.com')
        self.bot.delete_message.assert_called_once_with(-123, 10)

    def test_styled_links_reach_media_buttons(self):
        self.bot.send_photo.return_value = photo(20)
        caption = '<a href="https://example.com" style="danger">Report</a>'
        self.assertTrue(media._process_single_media_with_retries(-123, photo(10), caption))
        button = self.bot.send_photo.call_args.kwargs['reply_markup'].keyboard[0][0]
        self.assertEqual(button.to_dict(), {'text': 'Report', 'url': 'https://example.com', 'style': 'danger'})

    def test_album_styles_are_removed_from_caption_and_kept_on_buttons(self):
        media.caption_getter.return_value = '<a href="https://example.com" style="danger">Report</a>'
        self.bot.send_media_group.return_value = [photo(20, 'new-album'), photo(21, 'new-album')]
        self.bot.send_message.return_value = SimpleNamespace(message_id=22)
        media._repost_group_media([photo(10, 'old-album'), photo(11, 'old-album')])
        sent_media = self.bot.send_media_group.call_args.args[1]
        self.assertEqual(sent_media[0].caption, '<a href="https://example.com">Report</a>')
        button = self.bot.send_message.call_args.kwargs['reply_markup'].keyboard[0][0]
        self.assertEqual(button.style, 'danger')

    def test_album_buttons_are_a_reply_and_caption_is_updated(self):
        self.bot.send_media_group.return_value = [photo(20, 'new-album'), photo(21, 'new-album')]
        self.bot.send_message.return_value = SimpleNamespace(message_id=22)
        media._repost_group_media([photo(10, 'old-album'), photo(11, 'old-album')])
        self.assertEqual(self.bot.send_message.call_args.kwargs['reply_to_message_id'], 20)
        self.save_album_reply.assert_called_once_with(-123, 'new-album', 22, [('💬 Contact', 'https://example.com', 'success')])
        self.bot.edit_message_caption.assert_called_once_with('News', chat_id=-123, message_id=20, parse_mode='HTML')
        self.assertEqual(self.bot.delete_message.call_count, 2)

    def test_album_keeps_inline_links_if_reply_fails(self):
        self.bot.send_media_group.return_value = [photo(20, 'new-album'), photo(21, 'new-album')]
        self.bot.send_message.side_effect = RuntimeError('cannot send reply')
        media._repost_group_media([photo(10, 'old-album'), photo(11, 'old-album')])
        self.bot.edit_message_caption.assert_not_called()
        self.save_album_reply.assert_not_called()

    def test_custom_caption_and_reset_use_buttons(self):
        media._edit_caption_with_links(-123, 10, 'New\n<a href="https://example.com">Contact</a>')
        args, kwargs = self.bot.edit_message_caption.call_args
        self.assertEqual(args[0], 'New')
        self.assertEqual(kwargs['reply_markup'].keyboard[0][0].text, 'Contact')
        media._edit_caption_with_links(-123, 10, 'Plain')
        self.assertIsNone(self.bot.edit_message_caption.call_args.kwargs['reply_markup'])

    def test_resend_preserves_buttons_without_duplicating_saved_text(self):
        source = photo(10)
        source.caption = 'News'
        source.content_type = 'photo'
        source.reply_markup = None
        media._send_unprotected_copy(-123, source)
        kwargs = self.bot.send_photo.call_args.kwargs
        self.assertEqual(kwargs['caption'], 'News')
        self.assertEqual(kwargs['reply_markup'].keyboard[0][0].text, '💬 Contact')

    def test_telegram_text_link_and_existing_buttons(self):
        source = photo(10)
        source.caption = 'Read me'
        source.caption_entities = [types.MessageEntity('text_link', 0, 7, url='https://example.org')]
        self.bot.send_photo.return_value = photo(20)
        self.assertTrue(media._process_single_media_with_retries(-123, source, media.caption_getter()))
        kwargs = self.bot.send_photo.call_args.kwargs
        self.assertEqual(kwargs['caption'], 'News')
        self.assertEqual([row[0].url for row in kwargs['reply_markup'].keyboard],
                         ['https://example.org', 'https://example.com'])
        source.reply_markup = types.InlineKeyboardMarkup.de_json({
            'inline_keyboard': [[{'text': 'Existing', 'url': 'https://example.net'}]],
        })
        self.assertEqual(media._message_url_buttons(source), [('Existing', 'https://example.net', 'success')])

    def test_album_resend_uses_saved_custom_buttons(self):
        source = photo(10, 'album')
        source.caption = 'News'
        source.content_type = 'photo'
        media.album_link_message_getter.return_value = {
            'message_id': 22, 'links': [['Custom', 'https://example.org']],
        }
        media._send_unprotected_copy(-123, source)
        rows = self.bot.send_photo.call_args.kwargs['reply_markup'].keyboard
        self.assertEqual([row[0].url for row in rows], ['https://example.org', 'https://example.com'])

    def test_album_edit_updates_existing_button_reply(self):
        media.album_link_message_getter.return_value = {'message_id': 22}
        media._edit_caption_with_links(-123, 20, 'New\n<a href="https://example.org">Site</a>', 'album')
        self.bot.edit_message_reply_markup.assert_called_once()
        self.save_album_reply.assert_called_once_with(-123, 'album', 22, [('Site', 'https://example.org', 'success')])
        self.assertEqual(self.bot.edit_message_caption.call_args.args[0], 'New')


if __name__ == '__main__':
    unittest.main()
