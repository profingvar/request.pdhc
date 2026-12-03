"""#1069: request's menu follows the common menu rules (operator 2026-12-02).

Row 1 starts with "PDHC / services" and holds only global choices; row 2 holds
request's own choices; neither row may wrap; no simulation/synthetic wording.
Through the real pages, as the logged-in (AUTH_DISABLED dev admin) user."""
import re
from unittest.mock import patch

import pytest

PAGES = ["/", "/patients", "/service-requests", "/docs", "/api"]


def _bars(html):
    m = re.search(r'<header class="pdhc-bars">(.*?)</header>', html, re.S)
    assert m, "no menu header"
    top = re.search(r'<nav class="pdhc-row pdhc-top" id="nav-top">(.*?)</nav>', m.group(1), re.S)
    sub = re.search(r'<nav class="pdhc-row pdhc-sub" id="nav-service"[^>]*>(.*?)</nav>', m.group(1), re.S)
    return m.group(1), top and top.group(1), sub and sub.group(1)


@pytest.mark.parametrize("path", PAGES)
def test_two_rows_and_services_first(client, path):
    r = client.get(path)
    assert r.status_code == 200, path
    bars, top, sub = _bars(r.get_data(as_text=True))
    assert top and sub, "both rows present"
    first = re.search(r'<a [^>]*href="([^"]+)"[^>]*>([^<]+)</a>', top)
    assert first.groups() == ("https://www.pdhc.se/services.html", "PDHC / services")
    assert re.search(r"simul|synt|synth", bars, re.I) is None


def test_request_choices_are_on_row_2_and_global_on_row_1(client):
    bars, top, sub = _bars(client.get("/").get_data(as_text=True))
    for href in ("/patients", "/service-requests", "/docs"):
        assert f'href="{href}"' in sub and f'href="{href}"' not in top, href
    assert 'id="nav-user"' in top and "Logout" in top and 'id="nav-api"' in top


def test_the_provider_api_page_is_an_admin_only_global_choice(client, app):
    from app.services.auth_service import create_dev_user
    with app.app_context():
        u = create_dev_user()
        u.role = "read_only"
        with patch("flask_login.utils._get_user", return_value=u):
            html = client.get("/docs").get_data(as_text=True)
        u.role = "admin"
    assert 'id="nav-api"' not in html and 'id="nav-service"' in html


def test_rows_cannot_wrap():
    """pdhc.css stacks `nav` in a column under 768px; the row classes must win."""
    from pathlib import Path
    base = (Path(__file__).parent.parent / "app/templates/base.html").read_text()
    rule = re.search(r"nav\.pdhc-row \{([^}]*)\}", base).group(1)
    for decl in ("flex-direction: row", "flex-wrap: nowrap", "overflow-x: auto", "white-space: nowrap"):
        assert decl in rule, decl
