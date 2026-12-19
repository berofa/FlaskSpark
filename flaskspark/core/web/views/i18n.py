"""Translations for scripts (flaskspark/i18n.js):

POST /api/i18n            {"keys": [...]} -> {key: translation}
GET  /api/i18n/catalog    ?modules=notes,core,app -> the whole catalogue of those parts (see catalogue())
POST /api/i18n/catalog    {"keys": [...], "plurals": [[singular, plural], ...], "modules": [...]} -> the same format,
                          also for single texts and plurals

GET  /api/i18n/script/<language>/<parts>/<digest>.js
                          the page's catalogue as a script for the layout (<script defer>): it hands the catalogue to
                          flaskspark/i18n.js; cached for a year while digest (a hash of its content) is the current one

A JSON list instead of FlaskSpark's comma separated GET parameter: source texts may contain commas.

The catalogue format: {"language": "de", "nplurals": 2, "plural": "(n != 1)", "texts": {source: translation},
"plurals": {singular: [form, ...]}}. The translations are the page's (the core's, the modules' and the app's catalogue
merged, a later one wins); the texts are those the named parts' own catalogues have.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path

from flask import abort, current_app, jsonify, request
from flask_babel import force_locale, get_locale, get_translations, gettext
from flaskspark.views.flaskspark_method_view import FlaskSparkMethodView

from flaskspark.core.web import OPEN

MAX_KEYS = 500
MAX_MODULES = 20
#: seconds a page catalogue (as a script) is kept before it is built again (new .mo files show after this at the latest)
SCRIPT_TTL = 60.0
YEAR = 365 * 24 * 3600
NO_PARTS = "-"
#: the parts that are no module: the core's catalogue and the application's own
CORE, APP = "core", "app"


def _plural_rule(locale: str) -> tuple[int, str]:
    from babel.messages.plurals import get_plural

    try:
        found = get_plural(locale)
        return found.num_plurals, found.plural_expr
    except Exception:  # noqa: BLE001 - a locale Babel doesn't know: English's rule
        return 2, "(n != 1)"


def _directory(name: str):
    """The catalogue directory of a part: "core", "app" or a loaded module's name (None if unknown)."""
    from flaskspark.core import config, modules, paths
    from flaskspark.core.web.app import CORE_LOCALES

    if name == CORE:
        return CORE_LOCALES
    if name == APP:
        from flask import current_app

        own = current_app.config.get("APP_LOCALES_DIR")
        if own:
            return Path(own)
        return paths.APP_DIR / "locales" if paths.APP_DIR is not None else None
    module = modules.get(config.load(), name)
    if module is None or not module.PACKAGE:
        return None
    found = modules.directory(module)
    return found / "locales" if found is not None else None


def catalogue(names, keys=(), plurals=()) -> dict:
    """The translations in the page's language for scripts: every text of the catalogues of the parts `names` (module
    names, "core", "app"), plus the single `keys` and `plurals` ([singular, plural] pairs)."""
    from flaskspark.core import i18n

    locale = get_locale()
    language = str(locale) if locale is not None else "en"
    nplurals, rule = _plural_rule(language)
    out = {"language": language, "nplurals": nplurals, "plural": rule, "texts": {}, "plurals": {}}
    merged = get_translations()
    entries = getattr(merged, "_catalog", None) or {}

    def forms_of(singular: str, plural: str = "", own=None) -> list[str]:
        for source in (entries, getattr(own, "_catalog", None) or {}):  # the page's, else the part's own
            found = [source.get((singular, index)) for index in range(nplurals)]
            if all(found):
                return found
        return [singular] + [plural or singular] * (nplurals - 1)  # not translated: the source texts

    for name in list(dict.fromkeys(names))[:MAX_MODULES]:
        directory = _directory(str(name))
        own = i18n.catalogue(directory, language) if directory is not None else None
        for key in getattr(own, "_catalog", None) or {}:
            if isinstance(key, tuple):
                singular, index = key
                if index == 0 and singular and "\x04" not in singular:
                    out["plurals"][singular] = forms_of(singular, own=own)
            elif key and "\x04" not in key:
                translated = merged.gettext(key)
                out["texts"][key] = own.gettext(key) if translated == key else translated
    for key in list(keys)[:MAX_KEYS]:
        if isinstance(key, str) and key:
            out["texts"][key] = gettext(key)
    for pair in list(plurals)[:MAX_KEYS]:
        if isinstance(pair, (list, tuple)) and len(pair) == 2 and all(isinstance(p, str) and p for p in pair):
            out["plurals"][pair[0]] = forms_of(pair[0], pair[1])
    return out


def page_parts(manifests) -> list[str]:
    """The parts whose catalogue a page gets in the browser: the module (or the app) that owns the request's view."""
    from flask import current_app

    view = current_app.view_functions.get(request.endpoint or "")
    owner = getattr(getattr(view, "view_class", None), "__module__", None) or getattr(view, "__module__", "") or ""
    for module in manifests:
        if module.PACKAGE and (owner == module.PACKAGE or owner.startswith(module.PACKAGE + ".")):
            return [module.NAME]
    if owner and not owner.startswith("flaskspark"):
        return [APP]
    return []


_scripts: dict[tuple[str, tuple[str, ...]], tuple[float, str, str]] = {}  # (language, parts) -> (built, body, digest)
_scripts_lock = threading.Lock()


def _script(language: str, parts: tuple[str, ...]) -> tuple[str, str]:
    """The catalogue of `parts` in `language` as a script, and the digest of its content (kept SCRIPT_TTL seconds).
    The script hands the catalogue to flaskspark/i18n.js, whether that module runs before or after it."""
    key = (language, parts)
    found = _scripts.get(key)
    if found is not None and time.monotonic() - found[0] < SCRIPT_TTL:
        return found[1], found[2]
    with force_locale(language):
        data = json.dumps(catalogue(list(parts)), ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    data = data.replace("</", "<\\/")
    body = (f"(globalThis.flasksparkI18nCatalogues ||= []).push({data});\n"
            "globalThis.flasksparkI18nAbsorb?.(globalThis.flasksparkI18nCatalogues.at(-1));\n")
    digest = hashlib.sha256(body.encode()).hexdigest()[:16]
    with _scripts_lock:
        if len(_scripts) > 500:
            _scripts.clear()
        _scripts[key] = (time.monotonic(), body, digest)
    return body, digest


def _language() -> str:
    locale = get_locale()
    return str(locale) if locale is not None else "en"


def script_url(parts) -> str:
    """The address of the page's catalogue as a script (layout): its content's digest in it, so it is cached for a
    year and a new catalogue gets a new address."""
    from flask import url_for

    names = tuple(dict.fromkeys(str(p) for p in parts or () if p))[:MAX_MODULES]
    language = _language()
    _body, digest = _script(language, names)
    return url_for("flaskspark_core_i18n_script", language=language, parts=",".join(names) or NO_PARTS, digest=digest)


class I18nView(FlaskSparkMethodView):
    url = "/api/i18n"
    endpoint = "flaskspark_core_i18n"
    area = OPEN

    def post(self):
        keys = (request.get_json(silent=True) or {}).get("keys") or []
        if not isinstance(keys, list):
            return jsonify({"error": "keys must be a list"}), 400
        return jsonify({key: gettext(key) for key in keys[:MAX_KEYS] if isinstance(key, str) and key})


class I18nCatalogueView(FlaskSparkMethodView):
    url = "/api/i18n/catalog"
    endpoint = "flaskspark_core_i18n_catalog"
    area = OPEN

    def get(self):
        names = [n.strip() for n in (request.args.get("modules") or "").split(",") if n.strip()]
        return jsonify(catalogue(names))

    def post(self):
        body = request.get_json(silent=True) or {}
        keys, plurals, names = body.get("keys") or [], body.get("plurals") or [], body.get("modules") or []
        if not all(isinstance(v, list) for v in (keys, plurals, names)):
            return jsonify({"error": "keys, plurals and modules must be lists"}), 400
        return jsonify(catalogue([str(n) for n in names], keys, plurals))


class I18nScriptView(FlaskSparkMethodView):
    url = "/api/i18n/script/<language>/<parts>/<digest>.js"
    endpoint = "flaskspark_core_i18n_script"
    area = OPEN

    def get(self, language, parts, digest):
        supported = [str(code) for code in current_app.config.get("BABEL_SUPPORTED_LOCALES") or ["en"]]
        if language not in supported:
            abort(404)
        names = tuple(n for n in parts.split(",") if n and n != NO_PARTS)[:MAX_MODULES]
        body, current = _script(language, names)
        response = current_app.response_class(body, mimetype="text/javascript")
        if digest == current:  # this very content: the browser keeps it (a new one has another address)
            response.cache_control.private = True
            response.cache_control.max_age = YEAR
            response.cache_control.immutable = True
        else:  # an old address (e.g. a page from before new translations): the current content, not to be kept
            response.cache_control.no_cache = True
        return response
