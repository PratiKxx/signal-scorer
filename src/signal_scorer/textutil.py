"""Small text helpers shared by stages."""
import html
import re

_TAG = re.compile(r"<[^>]+>")
_DROP = re.compile(r"<(script|style|noscript|svg)\b.*?</\1>", re.IGNORECASE | re.DOTALL)


def html_to_text(markup: str) -> str:
    """Visible-ish text from HTML. Unescapes twice because Greenhouse returns job content
    as escaped HTML ("&lt;p&gt;"), which only becomes tags after the first unescape."""
    if not markup:
        return ""
    markup = html.unescape(markup) if "&lt;" in markup else markup
    markup = _DROP.sub(" ", markup)
    return " ".join(html.unescape(_TAG.sub(" ", markup)).split())


def snippet(text: str, start: int, end: int, pad: int = 40) -> str:
    """The match plus a little context, used as human-checkable evidence."""
    return " ".join(text[max(0, start - pad): end + pad].split())
