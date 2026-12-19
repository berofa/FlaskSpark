"""Inline SVG logos (theme.yaml logo_inline) and the brand at run time (Module.branding())."""

import re
from dataclasses import replace

import pytest

from flaskspark.core import config, theme
from flaskspark.core.web import navigation

LOGO = """<?xml version="1.0" encoding="UTF-8"?>
<!-- a comment -->
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 30" width="100" height="30">
  <defs><linearGradient id="g"><stop offset="0" stop-color="var(--logo-warm)"/></linearGradient>
  <clipPath id="c"><rect width="10" height="10"/></clipPath><path id="p" d="M0 0"/></defs>
  <rect width="100" height="30" fill="url(#g)" clip-path="url(#c)"/><use href="#p"/><use xlink:href="#p"/>
  <rect fill="url(#elsewhere)"/>
</svg>"""


def test_svg_markup_prefixes_ids_and_strips_size():
    out = theme.svg_markup(LOGO, "a-", "brand-logo", 'My "Brand"')
    assert out.startswith('<svg role="img" aria-label="My &quot;Brand&quot;" class="brand-logo"')
    assert 'width="100"' not in out.split(">", 1)[0] and 'height="30"' not in out.split(">", 1)[0]
    assert 'viewBox="0 0 100 30"' in out
    assert 'id="a-g"' in out and 'id="a-c"' in out and 'id="a-p"' in out
    assert "url(#a-g)" in out and "url(#a-c)" in out
    assert 'href="#a-p"' in out and 'xlink:href="#a-p"' in out
    assert "url(#elsewhere)" in out  # not an id of this logo
    assert '<rect width="100" height="30" fill' in out  # inner elements keep their size
    assert "<?xml" not in out and "<!--" not in out


@pytest.mark.parametrize("bad", [
    "<svg><script>alert(1)</script></svg>",
    '<svg onload="alert(1)"></svg>',
    "<svg><foreignObject/></svg>",
    '<svg><a href="javascript:alert(1)"/></svg>',
    "<div>no svg</div>",
])
def test_svg_markup_refuses_unsafe(bad):
    with pytest.raises(ValueError):
        theme.svg_markup(bad, "a-")


def test_tokens_css():
    assert theme.tokens_css({"--logo-warm": "#ff8800", "--app-accent": "oklch(60% 0.2 280)"}) == (
        "--logo-warm: #ff8800; --app-accent: oklch(60% 0.2 280);")
    assert theme.tokens_css({}) == ""
    for name, value in [("color", "red"), ("--Upper", "red"), ("--a", "red; } body { x: y"), ("--a", "</style>"),
                        ("--a", ""), ("--a", "a\\62 c")]:
        with pytest.raises(ValueError):
            theme.tokens_css({name: value})


def test_theme_yaml_logo_inline(tmp_path):
    (tmp_path / "brand" / "images").mkdir(parents=True)
    (tmp_path / "brand" / "theme.yaml").write_text("title: Brand\nlogo: logo.svg\nlogo_inline: true\n")
    (tmp_path / "brand" / "images" / "logo.svg").write_text(LOGO)
    t = theme.DirectoryThemes(tmp_path, installed={}).get("brand")
    assert t.logo_inline is True and "logo_inline" not in t.extra
    assert theme.logo_svg(t) == LOGO
    (tmp_path / "brand" / "theme.yaml").write_text("title: Brand\nlogo: logo.png\n")
    t = theme.DirectoryThemes(tmp_path, installed={}).get("brand")
    assert t.logo_inline is False and theme.logo_svg(t) == ""


class _Module:
    NAME = "brand"

    def __init__(self, branding):
        self._branding = branding

    def branding(self):
        if isinstance(self._branding, Exception):
            raise self._branding
        return self._branding


def test_theme_tokens_from_modules():
    mods = [_Module(theme.Branding(tokens={"--a": "1", "--b": "2"})), _Module(None), _Module(RuntimeError("x")),
            _Module(theme.Branding(tokens={"--b": "3", "--bad": "x;y"}))]
    assert navigation.theme_tokens(mods) == "--a: 1; --b: 3;"
    assert navigation.theme_tokens([]) == ""


def test_layout_img_logo_by_default(client):
    html = client.get("/").get_data(as_text=True)
    assert 'class="brand-logo brand-logo--light' in html and "<img src=\"/theme/images/" in html
    assert 'id="app-theme-tokens"' not in html


def test_layout_inline_logo_and_tokens(client, app, monkeypatch, tmp_path):
    images = tmp_path / "images"
    images.mkdir()
    (images / "logo.svg").write_text(LOGO)
    inline = replace(theme.load(config.load()), directory=tmp_path, logo="logo.svg", logo_dark="logo.svg",
                     logo_inline=True)
    generated = LOGO.replace('viewBox="0 0 100 30"', 'viewBox="0 0 100 30" data-generated="1"')
    mods = [_Module(theme.Branding(tokens={"--logo-warm": "#123456"}, logo_svg=generated))]
    monkeypatch.setattr(navigation, "_brandings", lambda manifests: [m.branding() for m in mods])
    with app.test_request_context("/"):
        logo = str(navigation.theme_logo(inline, [], dark=False))
        dark = str(navigation.theme_logo(inline, [], dark=True))
    assert logo.startswith("<svg") and 'data-generated="1"' in logo and "brand-logo--light" in logo
    assert dark.startswith("<svg") and 'data-generated="1"' in dark  # no dark logo of its own: the light one
    prefix = re.compile(r'id="(lg\d+-)g"')
    assert prefix.search(logo).group(1) != prefix.search(dark).group(1)  # every copy its own ids
    monkeypatch.setattr(navigation, "_brandings", lambda manifests: [])
    with app.test_request_context("/"):
        plain = str(navigation.theme_logo(inline, [], dark=False))
    assert plain.startswith("<svg") and "data-generated" not in plain  # the theme's own file
    no_inline = replace(inline, logo_inline=False)
    with app.test_request_context("/"):
        assert str(navigation.theme_logo(no_inline, [])).startswith('<img src="/theme/images/logo.svg"')


def test_layout_branding_logo_as_image_without_logo_inline(app, monkeypatch):
    """Without logo_inline a module's SVG logo is an <img> of its own URL (SVG filters stay sharp, the browser caches
    it, the page does not carry it), checked first."""
    plain = replace(theme.load(config.load()), logo="logo.svg", logo_dark="logo.svg", logo_inline=False)
    monkeypatch.setattr(navigation, "_brandings", lambda manifests: [theme.Branding(logo_svg=LOGO)])
    with app.test_request_context("/"):
        logo = str(navigation.theme_logo(plain, [], dark=True, cls="x"))
    assert "data:" not in logo and 'class="brand-logo brand-logo--dark x"' in logo
    assert re.match(r'<img src="/theme/branding/[0-9a-f]{16}\.svg"', logo)
    monkeypatch.setattr(navigation, "_brandings", lambda manifests: [theme.Branding(logo_svg="<svg><script/></svg>")])
    with app.test_request_context("/"):
        assert str(navigation.theme_logo(plain, [])).startswith('<img src="/theme/images/logo.svg"')


def test_branding_logo_is_served_while_a_module_brands_with_it(client, monkeypatch):
    dark = LOGO.replace("100 30", "100 31")
    brandings = [theme.Branding(logo_svg=LOGO, logo_svg_dark=dark)]
    monkeypatch.setattr(navigation, "_brandings", lambda manifests: brandings)
    html = client.get("/").get_data(as_text=True)
    srcs = set(re.findall(r'<img src="(/theme/branding/[0-9a-f]{16}\.svg)"', html))
    assert len(srcs) == 2 and "data:image/svg" not in html
    for src in srcs:
        response = client.get(src)
        assert response.status_code == 200 and response.mimetype == "image/svg+xml"
        assert response.get_data(as_text=True) in (LOGO, dark)
        assert "immutable" in response.headers["Cache-Control"]
        assert "sandbox" in response.headers["Content-Security-Policy"]
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert "Set-Cookie" not in response.headers
    assert client.get("/theme/branding/0123456789abcdef.svg").status_code == 404
    brandings[:] = [theme.Branding(logo_svg="<svg><script/></svg>")]  # unsafe: never served
    import hashlib
    unsafe = hashlib.sha256(b"<svg><script/></svg>").hexdigest()[:16]
    assert client.get(f"/theme/branding/{unsafe}.svg").status_code == 404
    brandings.clear()  # the module no longer brands with them
    assert all(client.get(src).status_code == 404 for src in srcs)


def test_layout_renders_run_time_tokens(client, monkeypatch):
    monkeypatch.setattr(navigation, "_brandings", lambda manifests: [theme.Branding(tokens={"--logo-warm": "#123456"})])
    html = client.get("/").get_data(as_text=True)
    assert '<style id="app-theme-tokens">:root { --logo-warm: #123456; }</style>' in html
    assert html.index("theme.css") < html.index('id="app-theme-tokens"')
