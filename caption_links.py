"""Convert Telegram HTML caption anchors into inline URL buttons."""

from html.parser import HTMLParser
from html import escape
import re
from typing import NamedTuple
from urllib.parse import urlsplit

import telebot.types as telegram_types
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup


class CaptionLink(NamedTuple):
    label: str
    url: str
    style: str = 'success'


def normalize_link(link):
    """Accept both current links and older stored (label, URL) pairs."""
    label, url = link[:2]
    style = link[2] if len(link) > 2 else 'success'
    return CaptionLink(label, url, style if style in ('success', 'danger', 'primary') else 'success')


def link_button(link):
    label, url, style = normalize_link(link)
    return InlineKeyboardButton(label, url=url, style=style)


class _RichTextNode:
    def __init__(self, tag=None, attrs=None):
        self.tag = tag
        self.attrs = dict(attrs or [])
        self.children = []


class _RichTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _RichTextNode()
        self.stack = [self.root]

    def handle_data(self, data):
        self.stack[-1].children.append(data)

    def handle_starttag(self, tag, attrs):
        node = _RichTextNode(tag, attrs)
        self.stack[-1].children.append(node)
        if tag not in ('br', 'hr', 'img'):
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if self.stack[-1].tag == tag and tag not in ('br', 'hr', 'img'):
            self.stack.pop()

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break


def _rich_children(children):
    result = []
    for child in children:
        if isinstance(child, str):
            if result and isinstance(result[-1], str):
                result[-1] += child
            else:
                result.append(child)
            continue
        text = _rich_children(child.children)
        tag = child.tag
        class_name = {
            'b': 'RichTextBold', 'strong': 'RichTextBold',
            'i': 'RichTextItalic', 'em': 'RichTextItalic',
            'u': 'RichTextUnderline', 'ins': 'RichTextUnderline',
            's': 'RichTextStrikethrough', 'strike': 'RichTextStrikethrough', 'del': 'RichTextStrikethrough',
            'code': 'RichTextCode', 'pre': 'RichTextCode',
            'sub': 'RichTextSubscript', 'sup': 'RichTextSuperscript', 'mark': 'RichTextMarked',
        }.get(tag)
        if tag in ('tg-spoiler',) or (tag == 'span' and child.attrs.get('class') == 'tg-spoiler'):
            result.append(telegram_types.RichTextSpoiler(text=text))
        elif tag == 'a' and child.attrs.get('href'):
            url = child.attrs['href']
            if _button_url(url):
                label = _italic_button_label(_plain_rich_text(text))
                link = normalize_link((label, url, (child.attrs.get('style') or '').strip().lower()))
                result.append(telegram_types.RichTextButton(button=telegram_types.RichMessageButton(
                    text=link.label, url=link.url, style=link.style,
                )))
            else:
                result.append(telegram_types.RichTextUrl(text=text, url=url))
        elif tag == 'tg-emoji' and child.attrs.get('emoji-id'):
            alternative = ''.join(str(part) for part in text)
            result.append(telegram_types.RichTextCustomEmoji(
                custom_emoji_id=child.attrs['emoji-id'], alternative_text=alternative,
            ))
        elif class_name:
            result.append(getattr(telegram_types, class_name)(text=text))
        elif tag == 'br':
            result.append('\n')
        else:
            result.extend(text)
    return result


def caption_rich_text(caption_html):
    """Parse Telegram caption HTML into the rich-text objects used by Rich Messages."""
    parser = _RichTextParser()
    parser.feed(caption_html or '')
    parser.close()
    return _rich_children(parser.root.children)


def _plain_rich_text(items):
    output = []
    for item in items if isinstance(items, list) else [items]:
        if isinstance(item, str):
            output.append(item)
        elif hasattr(item, 'text'):
            output.append(_plain_rich_text(item.text))
    return ''.join(output)


def rich_text_to_html(rich_text):
    """Convert received Rich Message caption text back to Telegram HTML."""
    output = []
    tag_names = {
        'bold': 'b', 'italic': 'i', 'underline': 'u', 'strikethrough': 's',
        'code': 'code', 'spoiler': 'tg-spoiler', 'subscript': 'sub',
        'superscript': 'sup', 'marked': 'mark',
    }
    for item in rich_text if isinstance(rich_text, list) else [rich_text]:
        if isinstance(item, str):
            output.append(escape(item))
            continue
        kind = getattr(item, 'type', '')
        text = rich_text_to_html(getattr(item, 'text', '')) if hasattr(item, 'text') else ''
        if kind in tag_names:
            tag = tag_names[kind]
            output.append(f'<{tag}>{text}</{tag}>')
        elif kind == 'url':
            output.append(f'<a href="{escape(getattr(item, "url", ""), quote=True)}">{text}</a>')
        elif kind == 'button':
            button = getattr(item, 'button', None)
            url = escape(getattr(button, 'url', '') or '', quote=True)
            style = getattr(button, 'style', None) or 'success'
            label = escape(getattr(button, 'text', '') or '')
            if url:
                output.append(f'<a href="{url}" style="{escape(style, quote=True)}">{label}</a>')
        elif kind == 'custom_emoji':
            emoji_id = escape(getattr(item, 'custom_emoji_id', ''), quote=True)
            output.append(f'<tg-emoji emoji-id="{emoji_id}">{escape(getattr(item, "alternative_text", ""))}</tg-emoji>')
        else:
            output.append(text)
    return ''.join(output)


def rich_button_blocks(links):
    """Build Rich Message button-row blocks for converted caption links."""
    normalized = [normalize_link(link) for link in links[:100]]
    blocks = []
    for start in range(0, len(normalized), 8):
        buttons = [
            telegram_types.RichMessageButton(text=_italic_button_label(label), url=url, style=style)
            for label, url, style in normalized[start:start + 8]
        ]
        blocks.append(telegram_types.InputRichBlockButtons(buttons=buttons, align='left'))
    return blocks


def _italic_button_label(label):
    """Use Unicode italic letters because Telegram button labels cannot use italic entities."""
    italic = {}
    for codepoint in range(ord('A'), ord('Z') + 1):
        italic[codepoint] = chr(codepoint - ord('A') + 0x1D434)
    for codepoint in range(ord('a'), ord('z') + 1):
        italic[codepoint] = '\u210e' if codepoint == ord('h') else chr(codepoint - ord('a') + 0x1D44E)
    return str(label).translate(italic)


def _button_url(value):
    if not value or any(character.isspace() or ord(character) < 32 for character in value):
        return False
    try:
        parsed = urlsplit(value)
        return parsed.scheme.lower() in ('http', 'https', 'tg') and bool(parsed.hostname)
    except ValueError:
        return False


class _ButtonStyleSetter(HTMLParser):
    def __init__(self, source, style):
        super().__init__(convert_charrefs=False)
        self.source = source
        self.style = style
        self.line_offsets = [0]
        for index, character in enumerate(source):
            if character == '\n':
                self.line_offsets.append(index + 1)
        self.replacements = []

    def _position(self):
        line, column = self.getpos()
        return self.line_offsets[line - 1] + column

    def handle_starttag(self, tag, attrs):
        if tag.lower() != 'a' or not _button_url(dict(attrs).get('href')):
            return
        start = self._position()
        end = start + len(self.get_starttag_text())
        attributes = [(key, value) for key, value in attrs if key.lower() != 'style']
        attributes.append(('style', self.style))
        replacement = '<a' + ''.join(
            f' {key}="{escape(value or "", quote=True)}"' for key, value in attributes
        ) + '>'
        self.replacements.append((start, end, replacement))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)


def set_caption_button_style(caption_html, style):
    """Apply one button style to every convertible link in caption HTML."""
    source = caption_html or ''
    if style not in ('success', 'danger', 'primary'):
        return source
    parser = _ButtonStyleSetter(source, style)
    parser.feed(source)
    parser.close()
    for start, end, replacement in reversed(parser.replacements):
        source = source[:start] + replacement + source[end:]
    return source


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
        self.tag_replacements = []

    def _position(self):
        line, column = self.getpos()
        return self.line_offsets[line - 1] + column

    def handle_starttag(self, tag, attrs):
        if tag != 'a':
            return
        attributes = dict(attrs)
        start = self._position()
        if 'style' in attributes:
            # The style belongs to the button and is not a Telegram HTML attribute.
            url = attributes.get('href')
            replacement = f'<a href="{escape(url, quote=True)}">' if url else '<a>'
            self.tag_replacements.append((start, start + len(self.get_starttag_text()), replacement))
        if self.open_anchor is not None:
            # Nested anchors are invalid HTML. Leave them in the caption.
            self.open_anchor = None
            return
        url = attributes.get('href')
        self.open_anchor = (start, start + len(self.get_starttag_text()), url, attributes.get('style'))

    def handle_startendtag(self, tag, attrs):
        pass

    def handle_endtag(self, tag):
        if tag != 'a' or self.open_anchor is None:
            return
        start, content_start, url, style = self.open_anchor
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
            link = normalize_link((label, url, (style or '').strip().lower()))
            self.anchors.append((start, end, link))


def telegram_caption_html(caption_html):
    """Remove button-only style attributes before sending HTML to Telegram."""
    source = caption_html or ''
    parser = _AnchorFinder(source)
    parser.feed(source)
    parser.close()
    for start, end, replacement in reversed(parser.tag_replacements):
        source = source[:start] + replacement + source[end:]
    return source


def split_caption_links(caption_html):
    """Return caption HTML without convertible anchors and ordered styled links."""
    source = caption_html or ''
    parser = _AnchorFinder(source)
    parser.feed(source)
    parser.close()
    # Telegram limits an inline keyboard to 100 buttons. Keep extra links in the caption.
    anchors = parser.anchors[:100]
    if not anchors:
        return telegram_caption_html(source), []
    parts = []
    links = []
    previous = 0
    for start, end, link in anchors:
        parts.append(source[previous:start])
        links.append(link)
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
    return telegram_caption_html(remaining), links


def link_keyboard(links):
    """Build one button per row, or return None when there are no links."""
    if not links:
        return None
    markup = InlineKeyboardMarkup()
    for link in links[:100]:
        markup.row(link_button(link))
    return markup
