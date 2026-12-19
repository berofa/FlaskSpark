"""Themes: the branding of an application built on flaskspark.core (name, logos, colours, icons, default colour mode).

A theme is a directory with

    theme.yaml   title, short_name, logos (light and dark), favicon, theme_color, default_mode (light|dark|system),
                 font (optional Google Fonts family), footer text; for the home screen: apple_touch_icon and manifest
                 (a file in images/, or its fields: the layout serves them as /theme/manifest.webmanifest)
    theme.css    the theme's tokens and overrides (plain CSS, light-dark() for both colour modes, no SCSS)
    images/      logos and icons

With `logo_inline: true` in theme.yaml the layout puts SVG logos into the page itself instead of an <img>, so they may
use the theme's CSS custom properties (e.g. fill="var(--app-logo-warm)") and follow the colour mode. A module may
change the brand at run time (Module.branding(): tokens over theme.css, another SVG logo).

An application ships its theme as a package directory with an entry point (group flaskspark.themes: name -> package,
flaskspark.core.discovery); the classic layout keeps it in themes/<name>/ of the project. config.yaml `theme:` picks
one (APP_THEME overrides). The layout of flaskspark.core (flaskspark/core/web) only uses the theme's tokens
(--app-*, README «Themes») and the values of theme.yaml, so the same layout carries any brand.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

from . import paths

MODES = ("light", "dark", "system")


@dataclass(frozen=True)
class Theme:
    name: str
    directory: Path
    title: str
    short_name: str
    logo: str  # path inside images/ (light mode)
    logo_dark: str  # path inside images/ (dark mode)
    favicon: str
    theme_color: str = "#ffffff"
    theme_color_dark: str = "#000000"
    default_mode: str = "system"
    footer: str = ""
    apple_touch_icon: str = ""  # path inside images/ ("": none)
    manifest: str | dict | None = None  # a file inside images/, the fields of a generated manifest, or None
    logo_inline: bool = False  # SVG logos into the page (they may use the theme's custom properties)
    extra: dict = field(default_factory=dict)

    @property
    def stylesheet(self) -> Path:
        return self.directory / "theme.css"

    @property
    def manifest_file(self) -> str:
        """The manifest as a file inside images/ ("" when the manifest is generated or there is none)."""
        return self.manifest if isinstance(self.manifest, str) else ""


def manifest_data(theme: Theme, images_url: str) -> dict:
    """The web app manifest from theme.yaml `manifest:` (its fields; `true`: the defaults alone): name, short_name,
    start_url, display and the colours default to the theme's; icons name files inside images/ (absolute URLs and paths
    stay as they are). images_url: the URL of images/ (ends with a slash)."""
    fields = dict(theme.manifest) if isinstance(theme.manifest, dict) else {}
    data = {
        "name": theme.title,
        "short_name": theme.short_name,
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "theme_color": theme.theme_color_dark if theme.default_mode == "dark" else theme.theme_color,
        "background_color": theme.theme_color_dark if theme.default_mode == "dark" else theme.theme_color,
        **fields,
    }
    icons = []
    for icon in fields.get("icons") or ():
        icon = dict(icon) if isinstance(icon, dict) else {"src": str(icon)}
        src = str(icon.get("src", ""))
        if src and not src.startswith(("/", "http://", "https://", "data:")):
            icon["src"] = images_url + src
        icons.append(icon)
    if icons:
        data["icons"] = icons
    elif theme.apple_touch_icon:
        data["icons"] = [{"src": images_url + theme.apple_touch_icon, "sizes": "180x180", "type": "image/png"}]
    return data


class ThemeSource(ABC):
    """Where themes come from (today: directories on disk)."""

    @abstractmethod
    def get(self, name: str) -> Theme:
        """The theme `name`; KeyError if there is none."""

    @abstractmethod
    def names(self) -> list[str]:
        """Every theme this source has."""


BUILTIN_THEMES = Path(__file__).resolve().parent / "themes"


class DirectoryThemes(ThemeSource):
    """Themes as directories with a theme.yaml: the project's themes/<name>/ first, then the installed ones (entry
    points flaskspark.themes), then FlaskSpark's own (the neutral "default")."""

    def __init__(self, root: Path | None = None, installed: dict[str, Path] | None = None):
        from . import discovery

        self.roots = [Path(root or paths.THEMES_DIR), BUILTIN_THEMES]
        self.installed = discovery.themes() if installed is None else dict(installed)

    def _directory(self, name: str) -> Path | None:
        candidates = [self.roots[0] / name, self.installed.get(name), *(root / name for root in self.roots[1:])]
        return next((c for c in candidates if c is not None and (c / "theme.yaml").is_file()), None)

    def names(self) -> list[str]:
        found = {p.parent.name for root in self.roots for p in root.glob("*/theme.yaml")}
        return sorted(found | {n for n, d in self.installed.items() if (d / "theme.yaml").is_file()})

    def get(self, name: str) -> Theme:
        directory = self._directory(name)
        if directory is None:
            raise KeyError(f"no theme {name!r} (an entry point in flaskspark.themes, or themes/{name}/theme.yaml)")
        description = directory / "theme.yaml"
        data = yaml.safe_load(description.read_text()) or {}
        mode = data.get("default_mode", "system")
        if mode not in MODES:
            raise ValueError(f"theme {name!r}: default_mode must be one of {MODES}")
        known = {"title", "short_name", "logo", "logo_dark", "favicon", "theme_color", "theme_color_dark", "footer",
                 "apple_touch_icon", "manifest", "logo_inline"}
        manifest = data.get("manifest")
        if manifest is True:
            manifest = {}
        elif manifest is False or manifest == "":
            manifest = None
        elif manifest is not None and not isinstance(manifest, (str, dict)):
            raise ValueError(f"theme {name!r}: manifest must be a file inside images/, its fields or true")
        return Theme(
            name=name,
            directory=directory,
            title=data.get("title") or name,
            short_name=data.get("short_name") or data.get("title") or name,
            logo=data.get("logo", "logo.svg"),
            logo_dark=data.get("logo_dark") or data.get("logo", "logo.svg"),
            favicon=data.get("favicon", "favicon.svg"),
            theme_color=data.get("theme_color", "#ffffff"),
            theme_color_dark=data.get("theme_color_dark", "#000000"),
            default_mode=mode,
            footer=data.get("footer", ""),
            apple_touch_icon=data.get("apple_touch_icon") or "",
            manifest=manifest,
            logo_inline=bool(data.get("logo_inline", False)),
            extra={k: v for k, v in data.items() if k not in known | {"default_mode"}},
        )


def load(cfg, source: ThemeSource | None = None) -> Theme:
    """The theme config.yaml names."""
    return (source or DirectoryThemes()).get(cfg.theme)


# ---------------------------------------------------------------------------------------------------- inline SVG logos
_UNSAFE_SVG = re.compile(r"<\s*(script|foreignObject|iframe)\b|\son[a-z]+\s*=|javascript:", re.IGNORECASE)
_PROLOG = re.compile(r"^\s*(<\?xml[^>]*\?>\s*)?(<!DOCTYPE[^>]*>\s*)?(<!--.*?-->\s*)*", re.DOTALL)
_ROOT_SIZE = re.compile(r'(<svg\b[^>]*?)\s(?:width|height)="[^"]*"')


def svg_markup(svg: str, prefix: str, css_class: str = "", label: str = "") -> str:
    """An SVG document as markup for the page: without XML prolog, the root without width/height (the CSS sizes it),
    with a class and an accessible name, and every id (with its references url(#…), href="#…") prefixed, so that
    several copies on one page do not share gradients or clip paths. ValueError for scripts, event handlers and
    foreign content (only the theme's own files and generated logos come here)."""
    if _UNSAFE_SVG.search(svg):
        raise ValueError("SVG logo with script, event handler or foreign content")
    svg = _PROLOG.sub("", svg, count=1)
    if not svg.lstrip().startswith("<svg"):
        raise ValueError("not an SVG document")
    while _ROOT_SIZE.match(svg.lstrip()):
        svg = _ROOT_SIZE.sub(r"\1", svg.lstrip(), count=1)
    ids = set(re.findall(r'\bid="([^"]+)"', svg))
    if ids:
        svg = re.sub(r'\bid="([^"]+)"', lambda m: f'id="{prefix}{m.group(1)}"', svg)
        svg = re.sub(r"url\(#([^)\s]+)\)", lambda m: f"url(#{prefix}{m.group(1)})" if m.group(1) in ids else m.group(0), svg)
        svg = re.sub(r'((?:xlink:)?href)="#([^"]+)"',
                     lambda m: f'{m.group(1)}="#{prefix}{m.group(2)}"' if m.group(2) in ids else m.group(0), svg)
    attrs = ' role="img"'
    if label:
        attrs += f' aria-label="{_attr(label)}"'
    if css_class:
        attrs += f' class="{_attr(css_class)}"'
    return re.sub(r"<svg\b", "<svg" + attrs, svg, count=1)


def _attr(value: str) -> str:
    return value.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


@lru_cache(maxsize=16)
def _read(path: Path, mtime: float) -> str:
    return path.read_text(encoding="utf-8")


def logo_svg(theme: Theme, dark: bool = False) -> str:
    """The theme's SVG logo (light or dark) as text; "" when the logo is no SVG."""
    name = theme.logo_dark if dark else theme.logo
    path = theme.directory / "images" / name
    if path.suffix.lower() != ".svg" or not path.is_file():
        return ""
    return _read(path, path.stat().st_mtime)


# ---------------------------------------------------------------------------------------------- tokens at run time
_TOKEN_NAME = re.compile(r"^--[a-z0-9][a-z0-9-]*$")
_TOKEN_VALUE = re.compile(r"^[^;{}<>\\]*$")


@dataclass(frozen=True)
class Branding:
    """What a module changes at run time (Module.branding()): custom properties over theme.css and other SVG logos
    (markup; "" keeps the theme's): inline with logo_inline, else an <img> of /theme/branding/<digest>.svg."""

    tokens: dict = field(default_factory=dict)
    logo_svg: str = ""
    logo_svg_dark: str = ""


def tokens_css(tokens: dict) -> str:
    """Custom properties as declarations ("--a: 1; --b: 2;"); names must be --lower-case, values must not end the
    declaration or the style block (no ; { } < > \\). ValueError otherwise."""
    out = []
    for name, value in tokens.items():
        value = str(value).strip()
        if not _TOKEN_NAME.match(str(name)) or not value or not _TOKEN_VALUE.match(value) or "</" in value:
            raise ValueError(f"invalid token {name!r}: {value!r}")
        out.append(f"{name}: {value};")
    return " ".join(out)
