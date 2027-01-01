"""T-0033: clean_html keeps bleach.clean()'s behaviour on top of nh3.

Expected values in BLEACH_PARITY were produced by bleach 6.4.0.
"""
import time

import pytest

from app.services.html_sanitizer import clean_html

BLEACH_PARITY = [
    ('', ''),
    ('7c9e6679-7425-40de-944b-e07fc1f90ae7', '7c9e6679-7425-40de-944b-e07fc1f90ae7'),
    ('Å ä ö "q" \'s\'', 'Å ä ö "q" \'s\''),
    ('x\u00a0y', 'x\u00a0y'),
    # Text is escaped, never dropped.
    ('BP <140 & >90', 'BP &lt;140 &amp; &gt;90'),
    ('if x<y give 5 mg', 'if x&lt;y give 5 mg'),
    ('a <5 and c> d', 'a &lt;5 and c&gt; d'),
    ('<p>para</p>', '&lt;p&gt;para&lt;/p&gt;'),
    # Existing entities are not escaped twice.
    ('A &amp; B', 'A &amp; B'),
    ('&lt;b&gt;', '&lt;b&gt;'),
    # Allowed markup survives.
    ('<b>ok</b>', '<b>ok</b>'),
    ('<b>unclosed', '<b>unclosed</b>'),
    ('<strong class="x">s</strong>', '<strong>s</strong>'),
    ('<a href="https://x.se/?a=1" title="q">t</a>',
     '<a href="https://x.se/?a=1" title="q">t</a>'),
    # Active content does not.
    ('<script>alert(1)</script>', '&lt;script&gt;alert(1)&lt;/script&gt;'),
    ('<img src=x onerror=alert(1)>', '&lt;img src=x onerror=alert(1)&gt;'),
    ('<svg/onload=alert(1)>', '&lt;svg/onload=alert(1)&gt;'),
    ('<a href="javascript:alert(1)" onclick="x">t</a>', '<a>t</a>'),
    ('<a href="java&#115;cript:alert(1)">t</a>', '<a>t</a>'),
    ('<a href="data:text/html,x">t</a>', '<a>t</a>'),
    ('x<!-- <script>alert(1)</script> -->y', 'xy'),
]


@pytest.mark.parametrize('raw,expected', BLEACH_PARITY)
def test_matches_bleach(raw, expected):
    assert clean_html(raw) == expected


@pytest.mark.parametrize('raw', [r for r, _ in BLEACH_PARITY] + [
    '<scr<script>ipt>', '<<b>>', 'x<!-- open', '<a title="<script>">t</a>',
])
def test_idempotent_so_read_edit_save_does_not_grow(raw):
    once = clean_html(raw)
    assert clean_html(once) == once


@pytest.mark.parametrize('raw', [
    '<scr<script>ipt>alert(1)</script>', '<<script>>', 'x<!-- open <script>',
    '<b><script>alert(1)</script></b>', '<a title="<script>">t</a>',
    '<!-- --!><script>alert(1)</script>-->', '<math><mi><script>',
])
def test_no_script_tag_survives(raw):
    assert '<script' not in clean_html(raw).lower()


@pytest.mark.parametrize('value', [None, 5, b'x'])
def test_non_string_is_a_type_error(value):
    with pytest.raises(TypeError):
        clean_html(value)


@pytest.mark.parametrize('token', ['<!--', '<a ', '<'])
def test_hostile_repetition_is_linear(token):
    started = time.monotonic()
    clean_html(token * 20000)
    assert time.monotonic() - started < 2
