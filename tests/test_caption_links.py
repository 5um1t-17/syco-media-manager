import unittest

from caption_links import caption_rich_text, link_keyboard, rich_button_blocks, split_caption_links, telegram_caption_html


class CaptionLinksTests(unittest.TestCase):
    def test_extracts_links_and_preserves_formatting(self):
        caption = '<b>Weekly videos</b>\n<a href="https://example.com/?a=1&amp;b=2">💬 <i>Contact</i></a>\n<a href="tg://resolve?domain=test">Channel</a>'
        display, links = split_caption_links(caption)
        self.assertEqual(display, '<b>Weekly videos</b>')
        self.assertEqual(links, [('💬 Contact', 'https://example.com/?a=1&b=2', 'success'), ('Channel', 'tg://resolve?domain=test', 'success')])
        markup = link_keyboard(links)
        self.assertEqual(markup.keyboard[0][0].text, '💬 Contact')
        self.assertEqual(markup.keyboard[1][0].url, 'tg://resolve?domain=test')
        self.assertEqual(markup.keyboard[0][0].style, 'success')

    def test_only_link_leaves_no_caption(self):
        self.assertEqual(split_caption_links('<b><a href="https://example.com">Contact</a></b>'),
                         ('', [('Contact', 'https://example.com', 'success')]))

    def test_explicit_colors_and_telegram_html(self):
        caption = '<a href="https://example.com" style="success">Join</a>\n<a style="danger" href="https://example.org/?a=1&amp;b=2">Report</a>\n<a href="https://example.net" style="primary">More</a>'
        display, links = split_caption_links(caption)
        self.assertEqual(display, '')
        keyboard = link_keyboard(links)
        self.assertEqual([row[0].style for row in keyboard.keyboard], ['success', 'danger', 'primary'])
        self.assertEqual(keyboard.to_dict()['inline_keyboard'][1][0]['style'], 'danger')
        self.assertEqual(telegram_caption_html(caption),
                         '<a href="https://example.com">Join</a>\n<a href="https://example.org/?a=1&amp;b=2">Report</a>\n<a href="https://example.net">More</a>')
        rich_button = rich_button_blocks(links)[0].to_dict()['buttons'][1]
        self.assertEqual(rich_button, {
            'text': '\U0001d445\U0001d452\U0001d45d\U0001d45c\U0001d45f\U0001d461',
            'style': 'danger', 'url': 'https://example.org/?a=1&b=2',
        })
        self.assertEqual(rich_button_blocks(links)[0].to_dict()['align'], 'left')

    def test_caption_formatting_becomes_rich_message_text(self):
        formatted = caption_rich_text('<b>Bold</b> and <i>italic</i>')
        self.assertEqual([item.to_dict() if hasattr(item, 'to_dict') else item for item in formatted], [
            {'type': 'bold', 'text': ['Bold']}, ' and ', {'type': 'italic', 'text': ['italic']},
        ])

    def test_unsupported_or_incomplete_links_stay_in_caption(self):
        for caption in ('<a href="mailto:a@example.com">Email</a>',
                        '<a href="javascript:alert(1)">No</a>',
                        '<a href="https://example.com">Unclosed',
                        '&lt;a href="https://example.com"&gt;Text&lt;/a&gt;'):
            with self.subTest(caption=caption):
                self.assertEqual(split_caption_links(caption), (caption, []))

    def test_extra_links_remain_in_caption(self):
        caption = '\n'.join(f'<a href="https://example.com/{i}">{i}</a>' for i in range(101))
        display, links = split_caption_links(caption)
        self.assertEqual(len(links), 100)
        self.assertEqual(display, '<a href="https://example.com/100">100</a>')


if __name__ == '__main__':
    unittest.main()
