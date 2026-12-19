"""Static files without a session, and gzipped answers, in the core's web app (with sign-in: web/app_sso)."""
from __future__ import annotations

import gzip
import re

import pytest

from tests.core.sso import client_for, sso_app


@pytest.fixture(scope="module")
def sso(app):
    with sso_app() as sso_app_:
        yield sso_app_


def _static_urls(client) -> list[str]:
    html = client.get("/demo/notes", headers={"Accept-Encoding": "identity"}).get_data(as_text=True)
    urls = re.findall(r'rel="modulepreload" href="([^"]+)"', html)
    assert any(u.startswith("/static/") for u in urls) and any(u.startswith("/webcomponents/") for u in urls)
    return urls


def test_static_files_neither_read_nor_write_the_session(sso, monkeypatch):
    client = client_for(sso, "user")
    urls = _static_urls(client)
    interface = sso.session_interface
    base = type(interface).__mro__[1]
    calls = []
    monkeypatch.setattr(base, "_upsert_session", lambda self, *a: calls.append("write"))
    monkeypatch.setattr(base, "_retrieve_session_data", lambda self, *a: calls.append("read"))
    for url in urls[:5] + [next(u for u in urls if u.startswith("/webcomponents/"))]:
        response = client.get(url)
        assert response.status_code == 200, url
        assert "Set-Cookie" not in response.headers
        assert "cookie" not in (response.headers.get("Vary") or "").lower()
    assert calls == []


def test_pages_keep_the_session(sso):
    client = client_for(sso, "user")
    response = client.get("/demo/notes")
    assert response.status_code == 200
    assert "cookie" in (response.headers.get("Vary") or "").lower()


def test_pages_and_static_files_are_gzipped(sso):
    client = client_for(sso, "user")
    url = next(u for u in _static_urls(client) if u.endswith(".js") and u.startswith("/webcomponents/"))
    plain = client.get(url).get_data()
    zipped = client.get(url, headers={"Accept-Encoding": "gzip, deflate, br"})
    assert zipped.headers["Content-Encoding"] == "gzip"
    assert gzip.decompress(zipped.get_data()) == plain
    assert "immutable" in zipped.headers["Cache-Control"]
    page = client.get("/demo/notes", headers={"Accept-Encoding": "gzip"})
    assert page.headers["Content-Encoding"] == "gzip"
    assert b"</html>" in gzip.decompress(page.get_data())
