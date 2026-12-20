"""What the layout gets from the manifests: the navigation (groups and entries), the start page's tiles, the sections
modules add to pages, the templates of every page, the theme and the languages."""

from __future__ import annotations

import hashlib
import logging

from flask import request, url_for
from flask_babel import gettext

from flaskspark.core import config as _config, web
from flaskspark.core.module import page_sections


def _translate(text: str) -> str:
    return gettext(text) if text else text


def navigation(manifests) -> list[dict]:
    """Groups in the order of their first entry (modules in config order), entries by position; only what the visitor
    may use. An entry a module names in Module.nav_disabled() is "disabled" (greyed out, not clickable). Entries of the
    group "" stand without a heading of their own right below «Home», before every group."""
    groups: list[dict] = []
    disabled = {href for module in manifests for href in module.nav_disabled()}
    for module in manifests:
        for entry in module.NAVIGATION:
            if not web.can(entry.area):
                continue
            label = _translate(entry.group)
            group = next((g for g in groups if g["key"] == entry.group), None)
            if group is None:
                group = {"key": entry.group, "label": label, "items": []}
                groups.append(group)
            group["items"].append({"label": _translate(entry.label), "href": entry.href, "icon": entry.icon,
                                   "position": entry.position, "badge": entry.badge,
                                   "disabled": entry.href in disabled})
    groups.sort(key=lambda g: g["key"] != "")  # the entries without a group first (a stable sort keeps the rest)
    # counts of any module on an entry (Module.NAV_BADGES), each only for visitors with its own area
    extra = [b for module in manifests for b in module.NAV_BADGES if web.can(b.area)]
    for group in groups:
        group["items"].sort(key=lambda item: item["position"])
        for item in group["items"]:
            item["badges"] = [*([item["badge"]] if item["badge"] else []),
                              *(b.badge for b in extra if b.href == item["href"])]
    return groups


def active_href(groups: list[dict], path: str) -> str:
    """The entry of the current page: the longest href equal to the path or a prefix of it."""
    best = ""
    for group in groups:
        for item in group["items"]:
            href = item["href"]
            if (path == href or (href != "/" and path.startswith(href.rstrip("/") + "/"))) and len(href) > len(best):
                best = href
    return best


def tiles(manifests) -> list[dict]:
    out = []
    for module in manifests:
        for tile in module.TILES:
            if web.can(tile.area):
                out.append({"label": _translate(tile.label), "href": tile.href, "icon": tile.icon,
                            "description": _translate(tile.description), "position": tile.position,
                            "module": _translate(module.LABEL)})
    return sorted(out, key=lambda t: t["position"])


def current_language(locales: list[str]) -> str:
    """The page's language: the profile's (signed in), the cookie's, the browser's, the app's default."""
    from .language import select

    return select(locales)


def language_choice(locales: list[str]) -> str:
    """What the visitor chose (the profile's language, else the cookie's) or "system"."""
    from .language import choice

    return choice(locales)


def admin_links(manifests) -> list[dict]:
    """The admins' pages in the sidebar's footer: «Settings» (always: its tab «Data» shows what modules left behind);
    only with ADMIN."""
    if not web.can(web.ADMIN):
        return []
    return [{"label": gettext("Settings"), "href": "/settings", "icon": "gear"}]


def profile_link() -> str:
    """The signed-in user's profile («Accounts»), when it exists (sign-in, a module uses accounts)."""
    from .views.profile import available

    try:
        return "/profile" if available() else ""
    except Exception:  # noqa: BLE001 - the layout must render (e.g. the tables before the migration)
        return ""


def home_entry() -> bool:
    """Does the navigation start with «Home» («/»)? config.yaml `app.home_entry`: true or false; unset («auto»): only
    while «/» is the core's own start page (the modules' tiles), not when a module or the app answers «/» itself or
    `app.start` sends it elsewhere (then «Home» would only repeat an entry)."""
    from flaskspark.core import config

    setting = config.load().section("app").get("home_entry", "auto")
    if isinstance(setting, bool):
        return setting
    from flask import current_app

    from .views.home import HomeView

    if web.start_url():
        return False
    try:
        endpoint = current_app.url_map.bind("localhost").match("/", method="GET")[0]
    except Exception:  # noqa: BLE001 - nothing (or a redirect) on «/»
        return False
    return getattr(current_app.view_functions.get(endpoint), "view_class", None) is HomeView


def _status_placed(cfg, place: str) -> bool:
    from flaskspark.core import status

    try:
        return status.placed(cfg, place)
    except Exception:  # noqa: BLE001 - the layout must render
        return False


def context(cfg, theme, manifests, locales: list[str]) -> dict:
    groups = navigation(manifests)
    return {
        "app_title": theme.title,
        "theme": theme,
        "navigation": groups,
        "nav_active": active_href(groups, request.path),
        "home_entry": home_entry(),
        "home_tiles": lambda: tiles(manifests),
        "module_layouts": [t for m in manifests for t in m.LAYOUT],
        "page_sections": lambda page: page_sections(manifests, page),
        # config.yaml status.everyone: the services' status in the sidebar for everyone (else admins only)
        "status_for_me": lambda: web.can(web.ADMIN) or bool(_config.load().section("status").get("everyone", False)),
        # the tiles modules put into the navigation (StatusTile.PLACE = NAV): for everyone, when there are any
        "status_in_nav": lambda: _status_placed(cfg, "nav"),
        # config.yaml app.sign_out: false leaves «Sign out» out of the sidebar (e.g. a sign-in that is the company's)
        "sign_out": lambda: bool(_config.load().section("app").get("sign_out", True)),
        # config.yaml app.home_title: false leaves the start page's title (the app's name) out
        "home_title": lambda: bool(_config.load().section("app").get("home_title", True)),
        "can": web.can,
        "admin_links": admin_links(manifests),
        "profile_link": profile_link(),
        "access": web.get_access(),
        "locales": locales,
        "language": current_language(locales),
        "language_cookie": language_choice(locales),  # the visitor's choice: a code or "system" (the sidebar)
        "modules_enabled": [m.NAME for m in manifests],
        # the catalogue of the page's module for flaskspark/i18n.js (a page may name others: {% set i18n_modules = [...] %})
        "i18n_page_parts": lambda: _i18n_page_parts(manifests),
        "i18n_catalogue": _i18n_catalogue,
        "i18n_script": _i18n_script,
        "theme_logo": lambda dark=False, cls="": theme_logo(theme, manifests, dark, cls),
        "theme_tokens": lambda: theme_tokens(manifests),
    }


def _brandings(manifests) -> list:
    out = []
    for module in manifests:
        try:
            branding = module.branding()
        except Exception as exc:  # noqa: BLE001 - the page must render with the theme as it is
            logging.getLogger(__name__).warning("branding of %s: %s", module.NAME, exc)
            continue
        if branding is not None:
            out.append(branding)
    return out


def theme_tokens(manifests) -> str:
    """The modules' custom properties over theme.css as declarations ("" for none); invalid ones are left out."""
    from flaskspark.core import theme as _theme

    tokens = {}
    for branding in _brandings(manifests):
        tokens.update(branding.tokens or {})
    try:
        return _theme.tokens_css(tokens)
    except ValueError as exc:
        logging.getLogger(__name__).warning("theme tokens: %s", exc)
        return _theme.tokens_css({k: v for k, v in tokens.items() if _valid_token(k, v)})


def _valid_token(name, value) -> bool:
    from flaskspark.core import theme as _theme

    try:
        _theme.tokens_css({name: value})
        return True
    except ValueError:
        return False


def logo_digest(svg: str) -> str:
    """The name of a Branding logo's URL: its content's hash (a new logo, a new URL)."""
    return hashlib.sha256(svg.encode()).hexdigest()[:16]


def _safe_logo(svg: str, warn: bool = False) -> bool:
    from flaskspark.core import theme as _theme

    try:
        _theme.svg_markup(svg, "x-")  # the same checks as inline
    except ValueError as exc:
        if warn:
            logging.getLogger(__name__).warning("branding logo: %s", exc)
        return False
    return True


def branding_logos(manifests) -> dict[str, str]:
    """The SVG logos the modules brand with now (Module.branding()), safe ones only: digest -> SVG."""
    out = {}
    for branding in _brandings(manifests):
        for svg in (branding.logo_svg, branding.logo_svg_dark):
            if svg and _safe_logo(svg):
                out[logo_digest(svg)] = svg
    return out


_logo_count = 0


def theme_logo(theme, manifests, dark: bool = False, cls: str = ""):
    """The logo as markup for the page. A module's Branding SVG: inline with theme.yaml logo_inline, else an <img> of
    its own URL (/theme/branding/<digest>.svg, branding_logos(); browsers render SVG filters in an image sharper than
    inline, and cache it). No Branding: inline SVG of the theme with logo_inline, else an <img> of the theme's file.
    Every inline copy gets its own id prefix."""
    from markupsafe import Markup, escape

    from flaskspark.core import theme as _theme

    css = f"brand-logo brand-logo--{'dark' if dark else 'light'} {cls}".strip()

    def image(src: str):
        return Markup(f'<img src="{escape(src)}" alt="{escape(theme.title)}" class="{escape(css)}">')

    img = image(url_for("theme.static", filename="images/" + (theme.logo_dark if dark else theme.logo)))
    svg = ""
    for branding in _brandings(manifests):
        svg = (branding.logo_svg_dark if dark else branding.logo_svg) or branding.logo_svg or svg
    if not theme.logo_inline:
        if not svg:
            return img
        if not _safe_logo(svg, warn=True):
            return img
        return image(url_for("theme.branding_logo", digest=logo_digest(svg)))
    svg = svg or _theme.logo_svg(theme, dark)
    if not svg:
        return img
    global _logo_count
    _logo_count += 1
    try:
        return Markup(_theme.svg_markup(svg, f"lg{_logo_count}-", css, theme.title))
    except ValueError as exc:
        logging.getLogger(__name__).warning("inline logo: %s", exc)
        return img


def _i18n_page_parts(manifests) -> list[str]:
    from .views.i18n import page_parts

    return page_parts(manifests)


def _i18n_script(parts) -> str:
    """The address of the page's catalogue as a cached script, "" when it can't be built (the layout then puts the
    catalogue into the page)."""
    from .views.i18n import script_url

    try:
        return script_url(parts)
    except Exception as exc:  # noqa: BLE001 - the page must render
        logging.getLogger(__name__).warning("catalogue script for the page: %s", exc)
        return ""


def _i18n_catalogue(parts) -> dict:
    from .views.i18n import catalogue

    try:
        return catalogue(list(parts or ()))
    except Exception as exc:  # noqa: BLE001 - the page must render; the scripts ask the server instead
        logging.getLogger(__name__).warning("catalogue for the page: %s", exc)
        return {}
