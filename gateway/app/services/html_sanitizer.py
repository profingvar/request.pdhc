"""HTML sanitisation for user-supplied text (T-0033).

Replaces `bleach.clean()` (bleach is deprecated, GHSA-g75f-g53v-794x) with
nh3, keeping bleach's defaults: the same small tag/attribute/scheme allowlist,
and markup outside it ESCAPED rather than removed.

That last point is why this is not a bare `nh3.clean()`. nh3 DELETES what it
does not allow, so the clinical text "if x<y give 5 mg" would be stored as
"if x". Any `<` that does not open or close an allowed tag is therefore
escaped first. nh3 always runs last and alone decides what is safe; the
escaping step only preserves text.
"""
import re

import nh3

ALLOWED_TAGS = frozenset({
    'a', 'abbr', 'acronym', 'b', 'blockquote', 'code', 'em', 'i', 'li', 'ol',
    'strong', 'ul',
})
ALLOWED_ATTRIBUTES = {
    'a': {'href', 'title'},
    'abbr': {'title'},
    'acronym': {'title'},
}
ALLOWED_URL_SCHEMES = {'http', 'https', 'mailto'}

# A `<` that does not start a complete allowed tag. No backtracking across
# another `<`, so the scan stays linear on hostile input.
_TEXT_LT = re.compile(
    r'<(?!/?(?:' + '|'.join(sorted(ALLOWED_TAGS)) + r')(?:[\s/][^<>]*)?>)',
    re.IGNORECASE,
)


def _escape_text_lt(text):
    """Escape every `<` that is text, leaving closed comments for nh3 to drop."""
    last_comment_end = text.rfind('-->')

    def _escape(match):
        start = match.start()
        if text.startswith('<!--', start) and start + 2 <= last_comment_end:
            return '<'
        return '&lt;'

    return _TEXT_LT.sub(_escape, text)


def clean_html(text):
    """Return `text` safe to embed in HTML. Idempotent. TypeError on non-str."""
    if not isinstance(text, str):
        raise TypeError(f'expected str, got {type(text).__name__}')
    cleaned = nh3.clean(
        _escape_text_lt(text),
        tags=set(ALLOWED_TAGS),
        attributes=ALLOWED_ATTRIBUTES,
        url_schemes=ALLOWED_URL_SCHEMES,
        link_rel=None,
    )
    # nh3 serialises U+00A0 as an entity; bleach kept the character.
    return cleaned.replace('&nbsp;', '\u00a0')
