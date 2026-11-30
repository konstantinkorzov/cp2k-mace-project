#!/usr/bin/env python3
"""
Message translation (i18n) for user-facing text.

Usage:
    from i18n import tr
    print(tr("State accepted"))          # English by default
    tr("State accepted", "ru")           # Russian, if the catalogue has it

Language source (in order):
  * explicit `lang` argument;
  * environment CP2K_LANG (en|ru);
  * config.json -> language.value (en|ru), when the project config is present;
  * default "en".

The Russian catalogue lives in src/locales/ru.json as a plain data file:
source code stays ASCII, while translations may contain any characters.
A missing key falls back to the English text, so a forgotten translation is a
readability bug, never a crash.

This module deliberately does not shadow the `dict` builtin: the codebase uses
`dict(...)` everywhere to build snapshots and envelopes.
"""

import json
import os
import threading

DEFAULT_LANG = "en"
SUPPORTED = ("en", "ru")

_LOCK = threading.Lock()
_CATALOG: dict[str, str] | None = None
_CATALOG_SIG: tuple | None = None


def locales_path(lang: str = "ru") -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(here, "locales", f"{lang}.json")


def _signature(path: str):
    try:
        st = os.stat(path)
        return (path, int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (path, None, None)


def _load(lang: str = "ru") -> dict[str, str]:
    """Catalogue for `lang`, cached by (path, mtime, size)."""
    global _CATALOG, _CATALOG_SIG
    path = locales_path(lang)
    sig = _signature(path)
    with _LOCK:
        if _CATALOG is not None and _CATALOG_SIG == sig:
            return _CATALOG
        data: dict[str, str] = {}
        if sig[1] is not None:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    data = {str(k): str(v) for k, v in raw.items()
                            if isinstance(k, str) and isinstance(v, str)}
            except Exception:  # noqa: BLE001
                data = {}
        _CATALOG = data
        _CATALOG_SIG = sig
        return data


def _config_language() -> str | None:
    """language.value from config.json, if the file is found near this module."""
    for rel in (("config.json",), ("..", "config.json")):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), *rel)
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            continue
        entry = raw.get("language")
        if isinstance(entry, dict):
            value = entry.get("value")
        else:
            value = entry
        value = str(value or "").strip().lower()
        if value in SUPPORTED:
            return value
    return None


def language() -> str:
    """Current language: en or ru."""
    env = str(os.environ.get("CP2K_LANG") or "").strip().lower()
    if env in SUPPORTED:
        return env
    cfg = _config_language()
    if cfg in SUPPORTED:
        return cfg
    return DEFAULT_LANG


def tr(text: str, lang: str | None = None) -> str:
    """Translate English `text` to the selected language (fallback: itself)."""
    if not isinstance(text, str) or not text:
        return text
    lang = (lang or language()).strip().lower()
    if lang not in SUPPORTED or lang == "en":
        return text
    return _load(lang).get(text, text)


def trf(text: str, lang: str | None = None, **kw) -> str:
    """Translate an English template and substitute `{name}` placeholders.

    The catalogue keeps Russian templates with the same placeholders, so a
    sentence stays a single key instead of being glued together from
    fragments: trf("at most {n} per minute", n=60).
    """
    return tr(text, lang).format(**kw)


def tr_plural(text: str, count: int, lang: str | None = None) -> str:
    """Translate a countable phrase and append the number.

    The catalogue may provide "one" and "many" forms under "<text>#one" and
    "<text>#many"; without them the English text is used.
    """
    lang = (lang or language()).strip().lower()
    if lang not in SUPPORTED or lang == "en":
        return f"{text} {count}"
    catalog = _load(lang)
    key = f"{text}#one" if count == 1 else f"{text}#many"
    return f"{catalog.get(key, catalog.get(text, text))} {count}"


if __name__ == "__main__":
    demo = ["State accepted", "Fee too low", "Worker registered"]
    for item in demo:
        print(f"{item!r} -> {tr(item, 'ru')!r} (lang={language()})")
    print("plural:", tr_plural("block", 1), "/", tr_plural("blocks", 2))
