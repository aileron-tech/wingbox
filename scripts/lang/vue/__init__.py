"""Vue Single-File Component (.vue), Vite config, test-resource, and static Vuex support package."""
from __future__ import annotations

from .nuxt import (
    NUXT_CONFIG_NAMES,
    NuxtProjectConfig,
    canonical_nuxt_component_name,
    enrich_with_nuxt_auto_imports,
)
from .options_calls import OptionsApiFacts, extract_options_api_facts, node_end_line
from .sfc import parse_vue_sfc, vue_use_positions
from .test_resources import extract_static_test_resources, is_js_ts_test_path
from .vite import VITE_CONFIG_NAMES, ViteResolveOptions, load_vite_resolve_options
from .vuex_calls import extract_vuex_file_facts
from .vuex_store import enrich_with_vuex, vuex_uses_for_modules

__all__ = [
    "NUXT_CONFIG_NAMES",
    "NuxtProjectConfig",
    "OptionsApiFacts",
    "VITE_CONFIG_NAMES",
    "ViteResolveOptions",
    "canonical_nuxt_component_name",
    "enrich_with_nuxt_auto_imports",
    "enrich_with_vuex",
    "extract_options_api_facts",
    "extract_static_test_resources",
    "extract_vuex_file_facts",
    "is_js_ts_test_path",
    "load_vite_resolve_options",
    "node_end_line",
    "parse_vue_sfc",
    "vue_use_positions",
    "vuex_uses_for_modules",
]
