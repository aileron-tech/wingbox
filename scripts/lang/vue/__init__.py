"""Vue Single-File Component (.vue), Vite config, and static Vuex support package."""
from __future__ import annotations

from .sfc import parse_vue_sfc, vue_use_positions
from .vite import VITE_CONFIG_NAMES, ViteResolveOptions, load_vite_resolve_options
from .vuex_calls import extract_vuex_file_facts
from .vuex_store import enrich_with_vuex, vuex_uses_for_modules

__all__ = [
    "VITE_CONFIG_NAMES",
    "ViteResolveOptions",
    "enrich_with_vuex",
    "extract_vuex_file_facts",
    "load_vite_resolve_options",
    "parse_vue_sfc",
    "vue_use_positions",
    "vuex_uses_for_modules",
]
