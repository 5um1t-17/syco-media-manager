"""Convert Telegram HTML caption anchors into inline URL buttons."""

from html.parser import HTMLParser
import re
from urllib.parse import urlsplit

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup


def _button_url(value):
    if not value or any(character.isspace() or ord(character) < 32 for character in value):
        return False
    try:
        parsed = urlsplit(value)
        return parsed.scheme.lower() in ('http', 'https', 'tg') and bool(parsed.hostname)
    except ValueError:
        return False


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


class _AnchorFinder(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=False)
        self.source = source
        self.line_offsets = [0]
        for index, character in enumerate(source):
            if character == '\n':
                self.line_offsets.append(index + 1)
        self.open_anchor = None
        self.anchors = []

    def _position(self):
        line, column = self.getpos()
        return self.line_offsets[line - 1] + column

    def handle_starttag(self, tag, attrs):
        if tag != 'a':
            return
        if self.open_anchor is not None:
            # Nested anchors are invalid HTML. Leave them in the caption.
            self.open_anchor = None
            return
        url = dict(attrs).get('href')
        start = self._position()
        self.open_anchor = (start, start + len(self.get_starttag_text()), url)

    def handle_startendtag(self, tag, attrs):
        pass

    def handle_endtag(self, tag):
        if tag != 'a' or self.open_anchor is None:
            return
        start, content_start, url = self.open_anchor
        self.open_anchor = None
        end_start = self._position()
        end = self.source.find('>', end_start) + 1
        if not end or not _button_url(url):
            return
        label_parser = _VisibleText()
        label_parser.feed(self.source[content_start:end_start])
        label_parser.close()
        label = ' '.join(''.join(label_parser.parts).split())
        if label:
            self.anchors.append((start, end, label, url))


def split_caption_links(caption_html):
    """Return caption HTML without convertible anchors and ordered (label, URL) pairs."""
    source = caption_html or ''
    parser = _AnchorFinder(source)
    parser.feed(source)
    parser.close()
    # Telegram limits an inline keyboard to 100 buttons. Keep extra links in the caption.
    anchors = parser.anchors[:100]
    if not anchors:
        return source, []
    parts = []
    links = []
    previous = 0
    for start, end, label, url in anchors:
        parts.append(source[previous:start])
        links.append((label, url))
        previous = end
    parts.append(source[previous:])
    remaining = ''.join(parts).strip()
    # Remove empty formatting left around a converted link.
    empty_tag = re.compile(r'<(b|strong|i|em|u|ins|s|strike|del|code|pre|span|tg-spoiler)\b[^>]*>\s*</\1>', re.I)
    while True:
        cleaned = empty_tag.sub('', remaining)
        if cleaned == remaining:
            break
        remaining = cleaned
    remaining = re.sub(r'\n[ \t]*\n(?:[ \t]*\n)+', '\n\n', remaining).strip()
    return remaining, links


def link_keyboard(links):
    """Build one button per row, or return None when there are no links."""
    if not links:
        return None
    markup = InlineKeyboardMarkup()
    for label, url in links[:100]:
        markup.row(InlineKeyboardButton(label, url=url))
    return markup
