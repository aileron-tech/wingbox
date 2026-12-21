"""Synthetic tests for Vue Single-File Components (.vue), Vite aliases, template bindings, and Vuex static dispatch."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from scripts.lang.vue import (
    VITE_CONFIG_NAMES,
    ViteResolveOptions,
    enrich_with_vuex,
    extract_vuex_file_facts,
    load_vite_resolve_options,
    parse_vue_sfc,
    vue_use_positions,
    vuex_uses_for_modules,
)
from scripts.lang.vue.ast_utils import blank_preserving_newlines, byte_to_char_map, line_starts, offset_to_line_col
from scripts.lang.vue.options_calls import OptionsApiFacts, extract_options_api_facts, node_end_line
from scripts.lang.vue.template_expr import TemplateAnalysisSink, resolve_tag_or_dynamic_is
from scripts.lang.vue.template_scan import scan_sfc, scan_template
from scripts.lang.vue.test_resources import extract_static_test_resources, is_js_ts_test_path
from scripts.lang.vue.vite import load_vite_resolve_options as load_vite_opts
from scripts.lang.vue.vuex_calls import extract_vuex_file_facts as extract_vuex_calls
from scripts.lang.vue.vuex_defs import VuexFileState, extract_vuex_module_spec
from scripts.lang.vue.vuex_store import enrich_with_vuex as enrich_vuex_store

ENVIRONMENT = {
    **os.environ,
    "WINGBOX_JOBS": "1",
    "WINGBOX_POSITIONS_FILL": "0",
    "PYTHONPATH": os.pathsep.join(
        filter(None, (str(REPO_ROOT / "src"), str(REPO_ROOT / "scripts"), os.environ.get("PYTHONPATH", "")))
    ),
}


def _run_cli(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-P", "-m", "wingbox", *args],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=ENVIRONMENT,
        timeout=120,
    )


SYNTHETIC_PROJECT: dict[str, str] = {
    "ui/vite.config.mjs": """\
import { defineConfig } from 'vite'
import path from 'path'
import { fileURLToPath } from 'url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const resolve = (dir) => path.resolve(__dirname, dir)

export default defineConfig(({ mode }) => {
  return {
    resolve: {
      extensions: ['.mjs', '.js', '.mts', '.ts', '.jsx', '.tsx', '.json', '.vue'],
      alias: {
        '@': resolve('src'),
        '@static': resolve('static')
      }
    }
  }
})
""",
    "ui/src/main.js": """\
import router from './router'
import store from './store'

export function bootstrapApp() {
  return { router, store }
}
""",
    "ui/src/router/index.js": """\
import widgetRoutes from './widgets'

export default {
  routes: [...widgetRoutes]
}
""",
    "ui/src/router/widgets.js": """\
import WidgetsPage from '@/components/widgets/widgets'
import SpecTab from '@/components/widgets/SpecTab'
import WidgetsTab from '@/components/widgets/WidgetsTab'
import WidgetEditor from '@/components/widgets/widget'

export default [
  { path: '/widgets', component: WidgetsPage },
  { path: '/widgets/specs', component: SpecTab },
  { path: '/widgets/list', component: WidgetsTab },
  { path: '/widgets/:id', component: WidgetEditor },
  { path: '/widgets/lazy', component: () => import('@/components/widgets/LazyCard.vue') }
]
""",
    "ui/src/services/widgetService.js": """\
export const fetchTelemetry = (widgetId) => ({ widgetId, samples: [] })
export const addWidget = (payload) => ({ ok: true, payload })
export const editWidget = (id, payload) => ({ ok: true, id, payload })
""",
    "ui/src/store/index.js": """\
import { createStore } from 'vuex'
import widgets from './widgets'
import billing from './billing'

export default createStore({
  modules: {
    widgets,
    billing
  }
})
""",
    "ui/src/store/widgets/index.js": """\
import { actions } from './actions'
import { mutations } from './mutations'

export default {
  namespaced: true,
  state: () => ({ items: [], saving: false }),
  actions,
  mutations
}
""",
    "ui/src/store/widgets/mutations.js": """\
export const mutations = {
  SET_SAVING (state, flag) {
    state.saving = Boolean(flag)
  },
  SET_ITEMS (state, items) {
    state.items = items || []
  }
}
""",
    "ui/src/store/widgets/actions.js": """\
export const actions = {
  loadWidgets ({ commit }) {
    commit('SET_ITEMS', [])
  },
  addWidget ({ commit }, payload) {
    commit('SET_SAVING', true)
    return payload
  },
  editWidget ({ commit }, payload) {
    commit('SET_SAVING', false)
    return payload
  }
}
""",
    "ui/src/store/billing/index.js": """\
import { actions } from './actions'

export default {
  namespaced: true,
  actions
}
""",
    "ui/src/store/billing/actions.js": """\
export const actions = {
  addWidget ({ commit }, payload) {
    return payload
  },
  chargeAccount (_, amount) {
    return amount
  }
}
""",
    "ui/src/components/widgets/syncHistory.vue": """\
<template>
  <table class="sync-table">
    <tr v-for="entry in entries" :key="entry.id">
      <td v-if="entry.roamingEnabled">Active</td>
      <td v-else>Idle</td>
    </tr>
  </table>
</template>
<script>
export default {
  name: 'syncHistory',
  props: ['deviceIds', 'entries'],
  data () {
    return {
      columns: [{ field: 'roamingEnabled' }]
    }
  }
}
</script>
""",
    "ui/src/components/widgets/WidgetsTab.vue": """\
<template>
  <section>
    <a @click.prevent="sortRows('roamingEnabled')">Sort</a>
    <span>{{ count < 10 && item.roamingEnabled ? 'On' : 'Off' }}</span>
  </section>
</template>
<script>
export default {
  name: 'WidgetsTab',
  props: ['item', 'count'],
  methods: {
    sortRows (column) {
      return String(column).replace(/'/g, '')
    }
  }
}
</script>
<style scoped lang="less">
// Scoped styles don't leak into sibling tabs.
.tab-active { font-weight: 600; }
</style>
""",
    "ui/src/components/widgets/SpecTab.vue": """\
<template>
  <div>Specs</div>
</template>
<script lang="ts">
export interface SpecItem {
  readonly code: string
}
export default {
  name: 'SpecTab'
}
</script>
""",
    "ui/src/components/widgets/RegisteredOnlyPanel.vue": """\
<template>
  <aside>Registered only</aside>
</template>
<script>
export default {
  name: 'RegisteredOnlyPanel'
}
</script>
""",
    "ui/src/components/widgets/LazyCard.vue": """\
<template>
  <div>Lazy card</div>
</template>
<script setup lang="ts">
const label: string = 'lazy'
</script>
""",
    "ui/src/components/widgets/widgets.vue": """\
<template>
  <div class="widgets-shell">
    <!-- <RegisteredOnlyPanel /> -->
    <WidgetsTab :item="activeItem"></WidgetsTab>
    <spec-tab />
  </div>
</template>
<script>
import WidgetsTab from './WidgetsTab.vue'
import SpecTab from './SpecTab.vue'
import RegisteredOnlyPanel from './RegisteredOnlyPanel.vue'

export default {
  name: 'widgets',
  components: {
    WidgetsTab,
    SpecTab,
    RegisteredOnlyPanel
  },
  data () {
    return {
      activeItem: { roamingEnabled: false }
    }
  }
}
</script>
""",
    "ui/src/components/widgets/widget.vue": """\
<template>
  <form class="widget-editor">
    <!-- v-model="draftWidget.roamingEnabled" inside comment must be ignored -->
    <div class="field-row" data-hint="v-model=draftWidget.roamingEnabled">
      <input type="checkbox" v-model="draftWidget.roamingEnabled" id="roamingBox">
    </div>
    <span :class="currentWidget.roamingEnabled ? 'on' : 'off'">
      {{ currentWidget.roamingEnabled ? 'Enabled' : 'Disabled' }}
    </span>
    <template v-if="activeTab === 'history'">
      <SyncHistory :deviceIds="deviceIds" :entries="telemetryEntries"></SyncHistory>
    </template>
  </form>
</template>
<script>
import { fetchTelemetry } from '@/services/widgetService'
import SyncHistory from './syncHistory.vue'
// Wrong-case import must not match SpecTab.vue on case-insensitive file systems
import WrongCaseSpec from './spectab'

const EDIT_ACTION = 'widgets/editWidget'

export default {
  name: 'widget',
  components: {
    SyncHistory
  },
  data () {
    return {
      activeTab: 'history',
      deviceIds: [],
      telemetryEntries: [],
      currentWidget: { roamingEnabled: true },
      draftWidget: { id: 'w1', roamingEnabled: true }
    }
  },
  methods: {
    refreshTelemetry () {
      return fetchTelemetry(this.draftWidget.id)
    },
    submitNewWidget () {
      // this.$store.dispatch('widgets/fakeCommentAction')
      const literalText = 'widgets/addWidget'
      void literalText
      return this.$store.dispatch('widgets/addWidget', this.draftWidget)
    },
    saveExistingWidget () {
      return this.$store.dispatch(EDIT_ACTION, this.draftWidget)
    },
    runDynamicAction (actionName) {
      return this.$store.dispatch(actionName, this.draftWidget)
    }
  }
}
</script>
""",
    "ui/src/components/widgets/SetupHost.vue": """\
<template>
  <section>
    <SpecTab />
  </section>
</template>
<script lang="ts">
export const HOST_TAG = 'setup-host'
</script>
<script setup lang="ts">
import SpecTab from './SpecTab.vue'
import LazyCard from './LazyCard.vue'

const title = HOST_TAG
</script>
""",
    "ui/src/components/widgets/SignalMonitor.vue": """\
<template>
  <div class="monitor">Signal OK</div>
</template>
<script>
import { fetchTelemetry } from '@/services/widgetService'

export default {
  name: 'SignalMonitor',
  methods: {
    pollSignal (id) {
      return fetchTelemetry(id)
    }
  }
}
</script>
<style scoped>
.monitor { color: green; }
</style>
</style>
""",
}


class VueVuexSupportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmpdir.name).resolve()
        for rel, content in SYNTHETIC_PROJECT.items():
            target = cls.root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        built = _run_cli(cls.root, "build", str(cls.root), "--full")
        if built.returncode != 0:
            raise AssertionError(f"wingbox build failed:\nSTDOUT:\n{built.stdout}\nSTDERR:\n{built.stderr}")
        cls.build_stdout = built.stdout

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmpdir.cleanup()

    def test_step1_sfc_indexed_once_offsets_preserved_and_malformed_template_diagnosed(self) -> None:
        """/* REQ-VUE-001: Each .vue Single-File Component is indexed once, <script> and <script setup> blocks parse according to `lang` with exact 1-based line and column offsets, and malformed template or SFC tags emit a line-accurate diagnostic and incomplete-coverage marker while retaining <script> facts and leaving all other components searchable. */"""
        files_res = _run_cli(self.root, "files", "--json")
        self.assertEqual(0, files_res.returncode, files_res.stderr)
        payload = json.loads(files_res.stdout)
        facts = payload.get("facts", [])
        vue_paths = [
            fact["args"][0]
            for fact in facts
            if fact.get("fact") == "file" and str(fact["args"][0]).endswith(".vue")
        ]
        # Every .vue file (including SetupHost.vue with both <script> and <script setup>,
        # and SignalMonitor.vue with malformed closing </style>) is indexed exactly once.
        self.assertEqual(len(vue_paths), len(set(vue_paths)))
        self.assertEqual(9, len(vue_paths), vue_paths)

        # No Vue files remain in graph-unparsed.sexp
        unparsed_path = self.root / ".wingbox" / "graph-unparsed.sexp"
        if unparsed_path.exists():
            self.assertNotIn("Vue", unparsed_path.read_text(encoding="utf-8"))

        # SignalMonitor.vue has extra </style> at line 19: diagnostic reported + incomplete coverage,
        # while its <script> import of widgetService and pollSignal method are still retained!
        analyze_bad = _run_cli(self.root, "analyze", "ui/src/components/widgets/SignalMonitor.vue")
        self.assertEqual(0, analyze_bad.returncode, analyze_bad.stderr)
        self.assertIn("incomplete", analyze_bad.stdout)
        self.assertIn("(diagnostic ", analyze_bad.stdout)
        self.assertIn(":line 19", analyze_bad.stdout)
        self.assertIn("Invalid end tag", analyze_bad.stdout)
        self.assertIn("ui/src/services/widgetService", analyze_bad.stdout)
        self.assertIn("pollSignal", analyze_bad.stdout)

        # Valid SFCs with `<` inside mustache interpolations, regex quotes, and Less `// don't` comments emit zero diagnostics
        analyze_wtab = _run_cli(self.root, "analyze", "ui/src/components/widgets/WidgetsTab.vue")
        self.assertEqual(0, analyze_wtab.returncode, analyze_wtab.stderr)
        self.assertNotIn("(diagnostic ", analyze_wtab.stdout)
        self.assertNotIn(":incomplete", analyze_wtab.stdout)

        # Exact 1-based line offsets preserved in widget.vue (<script> starts at line 15):
        # import SyncHistory is on line 17; submitNewWidget on line 41; dispatch on line 45.
        mod_widget = _run_cli(self.root, "module", "ui/src/components/widgets/widget.vue", "--lines")
        self.assertEqual(0, mod_widget.returncode, mod_widget.stderr)
        self.assertIn("submitNewWidget 41", mod_widget.stdout)

    def test_step1_upgrade_invalidates_stale_unparsed_vue_cache(self) -> None:
        """/* REQ-VUE-002: Upgrading from an earlier cache schema invalidates stale cache entries and removes Vue from graph-unparsed.sexp so previously unparsed .vue files enter the graph automatically. */"""
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp).resolve()
            (proj / "src").mkdir(parents=True)
            (proj / "src" / "App.vue").write_text(
                "<template><div>Hello</div></template>\n<script>\nexport default { name: 'App' }\n</script>\n",
                encoding="utf-8",
            )
            wb = proj / ".wingbox"
            wb.mkdir()
            (wb / "cache.json").write_text(
                json.dumps({"schema_version": 8, "builder_fingerprint": "old", "entries": {}}),
                encoding="utf-8",
            )
            (wb / "graph-unparsed.sexp").write_text('(not-parsed-language "Vue" :files 1)\n', encoding="utf-8")

            rebuilt = _run_cli(proj, "build", str(proj))
            self.assertEqual(0, rebuilt.returncode, rebuilt.stderr)
            if (wb / "graph-unparsed.sexp").exists():
                self.assertNotIn("Vue", (wb / "graph-unparsed.sexp").read_text(encoding="utf-8"))
            impact_app = _run_cli(proj, "impact", "src/App.vue", "--json")
            self.assertEqual(0, impact_app.returncode, impact_app.stderr)
            doc = json.loads(impact_app.stdout)
            self.assertIsNone(doc["graph"].get("not_parsed") if doc["graph"] else None)

    def test_step2_vite_alias_bidirectional_imports_and_case_sensitivity(self) -> None:
        """/* REQ-VUE-003: Bidirectional JS, TS, and Vue import resolution statically reads Vite `resolve.alias` and `resolve.extensions` settings without executing project code, resolves explicit extensions, extensionless paths, and literal dynamic `import()`, preserves exact file-name case, and keeps .vue modules distinct from same-stem .js/.ts files. */"""
        # Router JS -> 5 Vue components (4 extensionless via Vite @ alias + 1 literal dynamic import)
        analyze_router = _run_cli(self.root, "analyze", "ui/src/router/widgets.js")
        self.assertEqual(0, analyze_router.returncode, analyze_router.stderr)
        for target_vue in (
            "ui/src/components/widgets/widgets.vue",
            "ui/src/components/widgets/SpecTab.vue",
            "ui/src/components/widgets/WidgetsTab.vue",
            "ui/src/components/widgets/widget.vue",
            "ui/src/components/widgets/LazyCard.vue",
        ):
            self.assertIn(target_vue, analyze_router.stdout)

        # Case sensitivity: './spectab' in widget.vue MUST NOT resolve to SpecTab.vue
        analyze_widget = _run_cli(self.root, "analyze", "ui/src/components/widgets/widget.vue")
        self.assertEqual(0, analyze_widget.returncode, analyze_widget.stderr)
        self.assertNotIn("SpecTab.vue", analyze_widget.stdout)

        # Reverse impact of widget.vue: router/widgets.js at depth 1, router/index.js at depth 2,
        # distinct from widgets.vue!
        impact_res = _run_cli(self.root, "impact", "ui/src/components/widgets/widget.vue", "2", "--json")
        self.assertEqual(0, impact_res.returncode, impact_res.stderr)
        impact_doc = json.loads(impact_res.stdout)["impact"][0]
        rows = {row["file"]: row for row in impact_doc["rows"]}
        self.assertIn("ui/src/router/widgets.js", rows)
        self.assertEqual(1, rows["ui/src/router/widgets.js"]["depth"])
        self.assertIn("ui/src/router/index.js", rows)
        self.assertEqual(2, rows["ui/src/router/index.js"]["depth"])
        self.assertEqual("ui/src/router/widgets.js", rows["ui/src/router/index.js"]["through"])
        self.assertNotIn("ui/src/components/widgets/widgets.vue", rows)

    def test_step3_template_registration_vs_rendering_and_v_model_location(self) -> None:
        """/* REQ-VUE-004: Vue template analysis keeps `imports`, Options API `registers`, template tag `renders` (PascalCase and kebab-case), and `v-model` / bound field accesses distinct with original 1-based locations, deduplicates multiple reasons onto one `impact` row per dependent file, and ignores comments and string literals. */"""
        # 1. syncHistory.vue is imported (L17), registered (L26), and rendered (L11) by widget.vue.
        # Impact must show widget.vue ONCE with both import and render reasons; telemetry field stays separate.
        imp_sync = _run_cli(self.root, "impact", "ui/src/components/widgets/syncHistory.vue", "2", "--json")
        self.assertEqual(0, imp_sync.returncode, imp_sync.stderr)
        sync_rows = [r for r in json.loads(imp_sync.stdout)["impact"][0]["rows"] if r["depth"] == 1]
        widget_rows = [r for r in sync_rows if r["file"] == "ui/src/components/widgets/widget.vue"]
        self.assertEqual(1, len(widget_rows), sync_rows)
        ways = {reason["way"] for reason in widget_rows[0]["reasons"]}
        self.assertIn("imports", ways)
        self.assertIn("renders", ways)
        # WidgetsTab.vue also mentions roamingEnabled, so verify no false edge between syncHistory.vue and WidgetsTab.vue
        self.assertFalse(any(r["file"].endswith("WidgetsTab.vue") for r in sync_rows))

        # 2. RegisteredOnlyPanel.vue is imported and registered in widgets.vue, and only appears inside an HTML comment
        # in <template>: registration without a live tag proves imports + registers ONLY, NOT renders!
        imp_reg_only = _run_cli(
            self.root, "impact", "ui/src/components/widgets/RegisteredOnlyPanel.vue", "1", "--json"
        )
        self.assertEqual(0, imp_reg_only.returncode, imp_reg_only.stderr)
        reg_rows = json.loads(imp_reg_only.stdout)["impact"][0]["rows"]
        self.assertEqual(1, len(reg_rows), reg_rows)
        self.assertEqual("ui/src/components/widgets/widgets.vue", reg_rows[0]["file"])
        reg_ways = {reason["way"] for reason in reg_rows[0]["reasons"]}
        self.assertIn("imports", reg_ways)
        self.assertIn("registers", reg_ways)
        self.assertNotIn("renders", reg_ways)

        # 3. SpecTab.vue is rendered via kebab-case <spec-tab /> in widgets.vue AND PascalCase <SpecTab /> in SetupHost.vue
        imp_spec = _run_cli(self.root, "impact", "ui/src/components/widgets/SpecTab.vue", "1", "--json")
        self.assertEqual(0, imp_spec.returncode, imp_spec.stderr)
        spec_by_file = {r["file"]: r for r in json.loads(imp_spec.stdout)["impact"][0]["rows"]}
        self.assertIn("renders", {x["way"] for x in spec_by_file["ui/src/components/widgets/widgets.vue"]["reasons"]})
        setup_ways = {x["way"] for x in spec_by_file["ui/src/components/widgets/SetupHost.vue"]["reasons"]}
        self.assertIn("imports", setup_ways)
        self.assertIn("renders", setup_ways)
        self.assertNotIn("registers", setup_ways)

        # 4. v-model="draftWidget.roamingEnabled" at widget.vue line 5: exact line, distinct from read-only field access,
        # comments and data-hint strings ignored!
        analyze_widget = _run_cli(self.root, "analyze", "ui/src/components/widgets/widget.vue")
        self.assertEqual(0, analyze_widget.returncode, analyze_widget.stderr)
        vmodel_lines = [
            line for line in analyze_widget.stdout.splitlines() if line.startswith("(template-bind ")
        ]
        self.assertTrue(
            any('v-model "draftWidget.roamingEnabled"' in line and ":line 5" in line for line in vmodel_lines),
            vmodel_lines,
        )
        # Line 3 comment and line 4 string attribute must NOT produce template-bind facts
        self.assertFalse(any(":line 3" in line or ":line 4" in line for line in vmodel_lines), vmodel_lines)

    def test_step4_static_vuex_dispatch_commit_namespaces_and_no_service_inference(self) -> None:
        """/* REQ-VUE-005: Static Vuex store indexing traces `createStore` / `new Vuex.Store` module trees and `namespaced: true` boundaries, resolves literal and constant-propagated `dispatch`, `commit`, `mapActions`, and `mapMutations` calls to exact handler definitions without matching across namespaces or inferring calls to unrelated service modules, and reports dynamic dispatch/commit targets as unresolved. */"""
        # widget.vue dispatches 'widgets/addWidget' (L45) and constant-propagated EDIT_ACTION 'widgets/editWidget' (L48)
        # -> must resolve to ui/src/store/widgets/actions.js (lines 5 and 9), NOT billing/actions.js and NOT widgetService.js!
        imp_actions = _run_cli(self.root, "impact", "ui/src/store/widgets/actions.js", "2", "--json")
        self.assertEqual(0, imp_actions.returncode, imp_actions.stderr)
        act_rows = {r["file"]: r for r in json.loads(imp_actions.stdout)["impact"][0]["rows"]}
        self.assertIn("ui/src/components/widgets/widget.vue", act_rows)
        w_row = act_rows["ui/src/components/widgets/widget.vue"]
        self.assertEqual(1, w_row["depth"])
        dispatch_reasons = [r for r in w_row["reasons"] if r["way"] == "dispatches"]
        self.assertEqual(1, len(dispatch_reasons), w_row)
        self.assertEqual(["widgets/addWidget", "widgets/editWidget"], dispatch_reasons[0]["names"])

        # Usages of ui/src/store/widgets/actions.js::addWidget and ::editWidget report exact handler lines (5 and 9)
        # and exact call lines in widget.vue (45 and 48)
        u_add = _run_cli(self.root, "usages", "ui/src/store/widgets/actions.js::addWidget", "--json")
        self.assertEqual(0, u_add.returncode, u_add.stderr)
        u_add_doc = json.loads(u_add.stdout)["usages"]
        self.assertEqual(5, u_add_doc["line"])
        self.assertTrue(
            any(r["file"] == "ui/src/components/widgets/widget.vue" and r["line"] == 45 for r in u_add_doc["rows"]),
            u_add_doc,
        )

        u_edit = _run_cli(self.root, "usages", "ui/src/store/widgets/actions.js::editWidget", "--json")
        self.assertEqual(0, u_edit.returncode, u_edit.stderr)
        u_edit_doc = json.loads(u_edit.stdout)["usages"]
        self.assertEqual(9, u_edit_doc["line"])
        self.assertTrue(
            any(r["file"] == "ui/src/components/widgets/widget.vue" and r["line"] == 48 for r in u_edit_doc["rows"]),
            u_edit_doc,
        )

        # Billing namespace also has addWidget, and must have ZERO edge from widget.vue!
        imp_billing = _run_cli(self.root, "impact", "ui/src/store/billing/actions.js", "2", "--json")
        self.assertEqual(0, imp_billing.returncode, imp_billing.stderr)
        billing_files = {r["file"] for r in json.loads(imp_billing.stdout)["impact"][0]["rows"]}
        self.assertNotIn("ui/src/components/widgets/widget.vue", billing_files)

        # Intra-module commit('SET_SAVING', ...) in widgets/actions.js resolves to widgets/mutations.js::SET_SAVING
        imp_mut = _run_cli(self.root, "impact", "ui/src/store/widgets/mutations.js", "1", "--json")
        self.assertEqual(0, imp_mut.returncode, imp_mut.stderr)
        mut_by_file = {r["file"]: r for r in json.loads(imp_mut.stdout)["impact"][0]["rows"]}
        self.assertIn("ui/src/store/widgets/actions.js", mut_by_file)
        commit_reasons = [r for r in mut_by_file["ui/src/store/widgets/actions.js"]["reasons"] if r["way"] == "commits"]
        self.assertTrue(commit_reasons, mut_by_file["ui/src/store/widgets/actions.js"])

        # widgetService.js defines addWidget and editWidget, yet neither widget.vue nor widgets/actions.js calls them!
        u_svc_add = _run_cli(self.root, "usages", "ui/src/services/widgetService.js::addWidget", "--json")
        self.assertEqual(0, u_svc_add.returncode, u_svc_add.stderr)
        self.assertEqual(0, json.loads(u_svc_add.stdout)["usages"]["uses"])

        # Dynamic dispatch(actionName) at widget.vue line 51 is reported as unresolved, not guessed!
        analyze_widget = _run_cli(self.root, "analyze", "ui/src/components/widgets/widget.vue")
        self.assertIn("(vuex-unresolved ", analyze_widget.stdout)
        self.assertIn(":line 51", analyze_widget.stdout)

    def test_step5_incremental_and_clean_build_agree_after_rename_and_delete(self) -> None:
        """/* REQ-VUE-006: Incremental (`wingbox build`) and clean (`wingbox build --full`) builds produce identical graph facts and reverse-impact results after renaming or deleting .vue components. */"""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve() / "proj"
            shutil.copytree(self.root, work, ignore=shutil.ignore_patterns(".wingbox"))
            first = _run_cli(work, "build", str(work), "--full")
            self.assertEqual(0, first.returncode, first.stderr)

            # Rename LazyCard.vue -> DeferredCard.vue (updating router & SetupHost) and delete RegisteredOnlyPanel.vue
            lazy_src = work / "ui/src/components/widgets/LazyCard.vue"
            deferred_dst = work / "ui/src/components/widgets/DeferredCard.vue"
            lazy_src.rename(deferred_dst)
            (work / "ui/src/components/widgets/RegisteredOnlyPanel.vue").unlink()

            router_path = work / "ui/src/router/widgets.js"
            router_path.write_text(
                router_path.read_text(encoding="utf-8").replace("LazyCard.vue", "DeferredCard.vue"),
                encoding="utf-8",
            )
            setup_path = work / "ui/src/components/widgets/SetupHost.vue"
            setup_path.write_text(
                setup_path.read_text(encoding="utf-8").replace("LazyCard.vue", "DeferredCard.vue"),
                encoding="utf-8",
            )

            inc = _run_cli(work, "build", str(work))
            self.assertEqual(0, inc.returncode, inc.stderr)
            inc_index = (work / ".wingbox" / "index.sexp").read_text(encoding="utf-8")
            inc_imp_proc = _run_cli(work, "impact", "ui/src/components/widgets/DeferredCard.vue", "2", "--json")
            self.assertEqual(0, inc_imp_proc.returncode, inc_imp_proc.stderr)
            inc_impact = inc_imp_proc.stdout

            clean = _run_cli(work, "build", str(work), "--full")
            self.assertEqual(0, clean.returncode, clean.stderr)
            clean_index = (work / ".wingbox" / "index.sexp").read_text(encoding="utf-8")
            clean_imp_proc = _run_cli(work, "impact", "ui/src/components/widgets/DeferredCard.vue", "2", "--json")
            self.assertEqual(0, clean_imp_proc.returncode, clean_imp_proc.stderr)
            clean_impact = clean_imp_proc.stdout

            self.assertEqual(clean_index, inc_index)
            self.assertEqual(json.loads(clean_impact)["impact"], json.loads(inc_impact)["impact"])

    def test_vue_submodules_direct_unit_contracts(self) -> None:
        """Direct in-process unit checks for scripts.lang.vue submodules."""
        sample = "<template>\n  <WidgetCard v-model=\"form.title\" />\n</template>\n<script setup lang=\"ts\">\nimport WidgetCard from './WidgetCard.vue'\n</script>\n"
        starts = line_starts(sample)
        self.assertEqual((2, 3), offset_to_line_col(starts, sample.index("<WidgetCard")))
        self.assertEqual(sample.count("\n"), blank_preserving_newlines(sample).count("\n"))
        self.assertEqual(4, len(byte_to_char_map("abc")))
        blocks, diags = scan_sfc(sample, starts)
        self.assertEqual(["template", "script"], [b.tag for b in blocks])
        self.assertEqual([], diags)
        tags, _interps, t_diags = scan_template(sample, blocks[0].content_start, blocks[0].content_end, starts)
        self.assertEqual(["WidgetCard"], [t.name for t in tags])
        self.assertEqual([], t_diags)
        self.assertIsNone(resolve_tag_or_dynamic_is(tags[0], {}, frozenset(), {}))
        self.assertIsNotNone(TemplateAnalysisSink([], [], []))
        self.assertIn("vite.config.mjs", VITE_CONFIG_NAMES)
        vite_opts = load_vite_opts(str(self.root / "ui/vite.config.mjs"))
        self.assertIsInstance(vite_opts, ViteResolveOptions)
        self.assertEqual(vite_opts, load_vite_resolve_options(str(self.root / "ui/vite.config.mjs")))
        vue_path = str(self.root / "ui/src/components/widgets/SetupHost.vue")
        vue_src = Path(vue_path).read_text(encoding="utf-8")
        parsed = parse_vue_sfc(vue_path, vue_src, "", 0.0)
        self.assertEqual("vue", parsed.language)
        self.assertTrue(vue_use_positions(vue_path, vue_src))
        self.assertTrue(callable(extract_options_api_facts))
        self.assertTrue(callable(node_end_line))
        self.assertIsNotNone(OptionsApiFacts())
        self.assertTrue(is_js_ts_test_path("ui/test/shared/editorForm.spec.js"))
        self.assertFalse(is_js_ts_test_path("ui/src/components/Editor.vue"))
        self.assertTrue(callable(extract_static_test_resources))
        self.assertIs(extract_vuex_file_facts, extract_vuex_calls)
        self.assertTrue(callable(extract_vuex_module_spec))
        self.assertIsNotNone(VuexFileState({}))
        self.assertIs(enrich_with_vuex, enrich_vuex_store)
        self.assertEqual({}, vuex_uses_for_modules({}, lambda _m, _s: None))

    def test_step6_diff_functions_vue_spans_styles_setup_ts_crlf_and_deleted_final_method(self) -> None:
        """/* REQ-VUE-007: `wingbox diff_functions` bounds Vue and TypeScript declarations to their syntax nodes within their `<script>` block (never extending the final method to EOF), intersects deleted lines with old spans and added lines with new spans across template/style deletions, multiple `<style>` blocks, `<script setup lang="ts">`, plain `.ts`, CRLF line endings, deleted final methods, and edits on both sides of `</script>`, with identical full and incremental build results. */"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "diff_repo"
            repo.mkdir()
            git_env = {
                **ENVIRONMENT,
                "GIT_AUTHOR_NAME": "Fixture",
                "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                "GIT_COMMITTER_NAME": "Fixture",
                "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            }
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, env=git_env)
            (repo / ".gitignore").write_text(".wingbox/\n", encoding="utf-8")

            editor_src = """\
<template>
  <div>
    <input v-model="draft.enabled">
    <button @click="save">Save</button>
  </div>
</template>
<style>
.banner { margin: 0 }
</style>
<script>
export default {
  name: 'Editor',
  data () { return { draft: { enabled: true } } },
  methods: {
    async save () {
      await this.refreshSlots()
    },
    async retry () {
      await this.refreshSlots()
    },
    async refreshSlots () {
      return 1
    }
  }
}
</script>
<style scoped>
input { color: red }
button { color: blue }
</style>
"""
            setup_ts_src = """\
<template>
  <section>{{ count }}</section>
</template>
<script setup lang="ts">
import { ref } from 'vue'
const count = ref<number>(0)
export function incrementCounter(step: number = 1): number {
  count.value += step
  return count.value
}
</script>
<style scoped>
section { padding: 4px }
</style>
"""
            plain_ts_src = """\
export function firstHelper(): number {
  return 10
}

export function finalHelper(): number {
  return 20
}
// trailing module note
"""
            crlf_src = (
                "<template>\r\n  <p>{{ label }}</p>\r\n</template>\r\n"
                "<script>\r\nexport default {\r\n  name: 'CrlfCard',\r\n"
                "  methods: {\r\n    formatLabel () {\r\n      return 'ok'\r\n    }\r\n  }\r\n}\r\n</script>\r\n"
                "<style>\r\np { color: green }\r\n</style>\r\n"
            )

            (repo / "Editor.vue").write_text(editor_src, encoding="utf-8")
            (repo / "CounterSetup.vue").write_text(setup_ts_src, encoding="utf-8")
            (repo / "helpers.ts").write_text(plain_ts_src, encoding="utf-8")
            (repo / "CrlfCard.vue").write_bytes(crlf_src.encode("utf-8"))

            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=git_env)
            subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", "commit", "-qm", "baseline"], check=True, env=git_env)
            self.assertEqual(0, _run_cli(repo, "build", str(repo), "--full").returncode)

            def assert_diff_fns(expected_qids: list[str]) -> None:
                inc_b = _run_cli(repo, "build", str(repo))
                self.assertEqual(0, inc_b.returncode, inc_b.stderr)
                inc_d = _run_cli(repo, "diff_functions", "HEAD")
                self.assertEqual(0, inc_d.returncode, inc_d.stderr)

                full_b = _run_cli(repo, "build", str(repo), "--full")
                self.assertEqual(0, full_b.returncode, full_b.stderr)
                full_d = _run_cli(repo, "diff_functions", "HEAD")
                self.assertEqual(0, full_d.returncode, full_d.stderr)
                self.assertEqual(full_d.stdout, inc_d.stdout)

                actual = [
                    line.split()[1]
                    for line in full_d.stdout.splitlines()
                    if line.startswith("(diff-fn ")
                ]
                self.assertEqual(expected_qids, actual, full_d.stdout)
                if not expected_qids:
                    self.assertIn("(diff-file ", full_d.stdout)
                    self.assertIn("(diff-functions-no-match ", full_d.stdout)

            # 1. Template deletion only -> no function
            (repo / "Editor.vue").write_text(editor_src.replace('    <input v-model="draft.enabled">\n', ""), encoding="utf-8")
            assert_diff_fns([])

            # 2. Style deletions in first, second, or both <style> blocks -> no function
            (repo / "Editor.vue").write_text(editor_src.replace("input { color: red }\n", ""), encoding="utf-8")
            assert_diff_fns([])
            (repo / "Editor.vue").write_text(
                editor_src.replace(".banner { margin: 0 }\n", "").replace("input { color: red }\n", ""),
                encoding="utf-8",
            )
            assert_diff_fns([])

            # 3. Template + style deletion together -> no function
            (repo / "Editor.vue").write_text(
                editor_src.replace('    <input v-model="draft.enabled">\n', "").replace("input { color: red }\n", ""),
                encoding="utf-8",
            )
            assert_diff_fns([])

            # 4. Change return value inside refreshSlots -> only refreshSlots
            (repo / "Editor.vue").write_text(editor_src.replace("return 1", "return 2"), encoding="utf-8")
            assert_diff_fns(["Editor.vue::refreshSlots"])

            # 5. Edits on both sides of </script>: method edit + style edit -> only refreshSlots
            (repo / "Editor.vue").write_text(
                editor_src.replace("return 1", "return 2").replace("button { color: blue }", "button { color: navy }"),
                encoding="utf-8",
            )
            assert_diff_fns(["Editor.vue::refreshSlots"])

            # 6. Delete the final method refreshSlots -> reports deleted Editor.vue::refreshSlots via old span
            deleted_final = editor_src.replace(
                "    ,\n    async refreshSlots () {\n      return 1\n    }",
                "",
            )
            if deleted_final == editor_src:
                deleted_final = editor_src.replace(
                    "\n    async refreshSlots () {\n      return 1\n    }",
                    "",
                )
            (repo / "Editor.vue").write_text(deleted_final, encoding="utf-8")
            assert_diff_fns(["Editor.vue::refreshSlots"])
            (repo / "Editor.vue").write_text(editor_src, encoding="utf-8")

            # 7. <script setup lang="ts">: style/template edits -> no function; fn edit -> incrementCounter
            (repo / "CounterSetup.vue").write_text(setup_ts_src.replace("section { padding: 4px }\n", ""), encoding="utf-8")
            assert_diff_fns([])
            (repo / "CounterSetup.vue").write_text(setup_ts_src.replace("count.value += step", "count.value += step * 2"), encoding="utf-8")
            assert_diff_fns(["CounterSetup.vue::incrementCounter"])
            (repo / "CounterSetup.vue").write_text(setup_ts_src, encoding="utf-8")

            # 8. Plain TS: trailing comment deletion -> no function; deleted final function -> helpers::finalHelper
            (repo / "helpers.ts").write_text(plain_ts_src.replace("// trailing module note\n", ""), encoding="utf-8")
            assert_diff_fns([])
            (repo / "helpers.ts").write_text(
                "export function firstHelper(): number {\n  return 10\n}\n",
                encoding="utf-8",
            )
            assert_diff_fns(["helpers::finalHelper"])
            (repo / "helpers.ts").write_text(plain_ts_src, encoding="utf-8")

            # 9. CRLF SFC: style edit -> no function; method edit -> formatLabel
            (repo / "CrlfCard.vue").write_bytes(crlf_src.replace("p { color: green }\r\n", "").encode("utf-8"))
            assert_diff_fns([])
            (repo / "CrlfCard.vue").write_bytes(crlf_src.replace("return 'ok'", "return 'ready'").encode("utf-8"))
            assert_diff_fns(["CrlfCard.vue::formatLabel"])

    def test_step7_local_options_api_method_calls_arrow_lexical_this_and_callchain(self) -> None:
        """/* REQ-VUE-008: Local Vue Options API `this.<method>()` calls resolve within component-bound methods and nested arrow functions while ignoring nested ordinary functions, dynamic properties, unrelated objects, other components, and ambiguous mixins; `usages`, `flow`, and `find_callchain` trace intra-component calls without creating self-imports. */"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "calls_repo"
            repo.mkdir()
            (repo / "MixinA.js").write_text("export default { methods: { sharedHelper () { return 'a' } } }\n", encoding="utf-8")
            (repo / "MixinB.js").write_text("export default { methods: { sharedHelper () { return 'b' } } }\n", encoding="utf-8")
            (repo / "OtherPanel.vue").write_text(
                "<template><div /></template>\n<script>\nexport default {\n  name: 'OtherPanel',\n"
                "  methods: {\n    refreshSlots () { return 99 },\n    onlyOther () { return 1 }\n  }\n}\n</script>\n",
                encoding="utf-8",
            )
            (repo / "Planner.vue").write_text(
                """\
<template>
  <div><button @click="save">Save</button></div>
</template>
<script>
import MixinA from './MixinA'
import MixinB from './MixinB'

export default {
  name: 'Planner',
  mixins: [MixinA, MixinB],
  methods: {
    async save () {
      await this.refreshSlots()
    },
    async retry (items) {
      const run = async () => {
        await this.refreshSlots()
      }
      function detached () {
        return this.refreshSlots()
      }
      const helperObj = {
        refreshSlots () { return 0 },
        invoke () { return this.refreshSlots() }
      }
      const key = 'refreshSlots'
      this[key]()
      helperObj.refreshSlots()
      this.onlyOther()
      this.sharedHelper()
      await run()
      return detached
    },
    async refreshSlots () {
      return 1
    }
  }
}
</script>
""",
                encoding="utf-8",
            )
            built = _run_cli(repo, "build", str(repo), "--full")
            self.assertEqual(0, built.returncode, built.stderr)

            # Exact 2 resolved calls in Planner.vue (line 13 in save, line 17 in arrow inside retry)
            usages_proc = _run_cli(repo, "usages", "Planner.vue::refreshSlots", "--json")
            self.assertEqual(0, usages_proc.returncode, usages_proc.stderr)
            u_doc = json.loads(usages_proc.stdout)["usages"]
            self.assertEqual(2, u_doc["uses"], u_doc)
            self.assertEqual(1, u_doc["files"], u_doc)
            self.assertEqual([13, 17], [row["line"] for row in u_doc["rows"]], u_doc)
            self.assertEqual(["call", "call"], [row["kind"] for row in u_doc["rows"]], u_doc)

            # OtherPanel.vue::refreshSlots and OtherPanel.vue::onlyOther must NOT get bound by name alone
            other_u = json.loads(_run_cli(repo, "usages", "OtherPanel.vue::refreshSlots", "--json").stdout)["usages"]
            self.assertEqual(0, other_u["uses"], other_u)
            only_other_u = json.loads(_run_cli(repo, "usages", "OtherPanel.vue::onlyOther", "--json").stdout)["usages"]
            self.assertEqual(0, only_other_u["uses"], only_other_u)

            # Function-level flow and find_callchain work without module-import fallback, and no self-import exists
            flow_proc = _run_cli(repo, "flow", "Planner.vue", "save")
            self.assertEqual(0, flow_proc.returncode, flow_proc.stderr)
            self.assertIn("(flow Planner.vue::save Planner.vue::refreshSlots :lang vue :via calls :depth 0)", flow_proc.stdout)

            chain_proc = _run_cli(repo, "find_callchain", "Planner.vue::save", "Planner.vue::refreshSlots")
            self.assertEqual(0, chain_proc.returncode, chain_proc.stderr)
            self.assertIn("(callchain-step 0 Planner.vue::save ", chain_proc.stdout)
            self.assertIn("(callchain-step 1 Planner.vue::refreshSlots ", chain_proc.stdout)
            self.assertNotIn("trying module-level path", chain_proc.stdout)

            impact_proc = _run_cli(repo, "impact", "Planner.vue", "2", "--json")
            self.assertEqual(0, impact_proc.returncode, impact_proc.stderr)
            self.assertEqual(0, json.loads(impact_proc.stdout)["impact"][0]["total"])

    def test_step8_static_test_resource_discovery_and_distinct_render_usages(self) -> None:
        """/* REQ-VUE-009: Static local `readFileSync(new URL(literal, import.meta.url))` reads in JS/TS tests create `:test-resource` `refs` dependencies (never runtime `imports`, dynamic paths, or external URLs) selected by `impact` and `affected-tests`, and `usages` exposes `import`, `register`, and `render` tag positions separately for PascalCase and kebab-case tags without conflating unused imports or named `<router-link>` routes. */"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "cov_repo"
            repo.mkdir()
            git_env = {
                **ENVIRONMENT,
                "GIT_AUTHOR_NAME": "Fixture",
                "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                "GIT_COMMITTER_NAME": "Fixture",
                "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            }
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, env=git_env)
            (repo / ".gitignore").write_text(".wingbox/\n", encoding="utf-8")

            files = {
                "ui/src/components/TabAlpha.vue": "<template><div>Alpha</div></template>\n<script>\nexport default { name: 'TabAlpha' }\n</script>\n",
                "ui/src/components/TabBeta.vue": "<template><div>Beta</div></template>\n<script>\nexport default { name: 'TabBeta' }\n</script>\n",
                "ui/src/components/UnusedBanner.vue": "<template><div>Unused</div></template>\n<script>\nexport default { name: 'UnusedBanner' }\n</script>\n",
                "ui/src/components/FormEditor.vue": "<template><form><input v-model=\"form.active\"></form></template>\n<script>\nexport default { name: 'FormEditor', data () { return { form: { active: true } } } }\n</script>\n",
                "ui/src/router/forms.js": (
                    "import TabAlpha from '../components/TabAlpha.vue'\n"
                    "import FormEditor from '../components/FormEditor.vue'\n"
                    "export default [\n"
                    "  { path: '/alpha', component: TabAlpha },\n"
                    "  { path: '/edit', name: 'form-edit', component: FormEditor }\n"
                    "]\n"
                ),
                "ui/src/components/TabsHost.vue": (
                    "<template>\n"
                    "  <div>\n"
                    "    <router-link :to=\"{ name: 'form-edit' }\">Edit</router-link>\n"
                    "    <TabAlpha></TabAlpha>\n"
                    "    <tab-beta />\n"
                    "  </div>\n"
                    "</template>\n"
                    "<script>\n"
                    "import TabAlpha from './TabAlpha.vue'\n"
                    "import TabBeta from './TabBeta.vue'\n"
                    "import UnusedBanner from './UnusedBanner.vue'\n"
                    "export default {\n"
                    "  name: 'TabsHost',\n"
                    "  components: {\n"
                    "    TabAlpha,\n"
                    "    TabBeta\n"
                    "  }\n"
                    "}\n"
                    "</script>\n"
                ),
                "ui/test/shared/formEditor.spec.js": (
                    "import { readFileSync } from 'node:fs'\n"
                    "export function testSourceContract(dynamicName) {\n"
                    "  const src = readFileSync(new URL('../../src/components/FormEditor.vue', import.meta.url), 'utf8')\n"
                    "  const dyn = readFileSync(new URL(`../../src/components/${dynamicName}.vue`, import.meta.url), 'utf8')\n"
                    "  const ext = readFileSync(new URL('https://example.invalid/FormEditor.vue', import.meta.url), 'utf8')\n"
                    "  const out = readFileSync(new URL('../../../../outside.vue', import.meta.url), 'utf8')\n"
                    "  return { src, dyn, ext, out }\n"
                    "}\n"
                ),
            }
            for rel, text in files.items():
                dest = repo / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(text, encoding="utf-8")

            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=git_env)
            subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", "commit", "-qm", "baseline"], check=True, env=git_env)
            self.assertEqual(0, _run_cli(repo, "build", str(repo), "--full").returncode)

            # 1. Test-resource dependency: zero runtime imports from formEditor.spec.js, yet present in impact & affected-tests
            spec_mod = _run_cli(repo, "module", "ui/test/shared/formEditor.spec.js")
            self.assertEqual(0, spec_mod.returncode, spec_mod.stderr)
            self.assertNotIn("(imports ", spec_mod.stdout)
            self.assertIn("(refs ui/test/shared/formEditor.spec ui/src/components/FormEditor.vue :test-resource)", spec_mod.stdout)

            imp_editor = json.loads(_run_cli(repo, "impact", "ui/src/components/FormEditor.vue", "2", "--json").stdout)
            dep_by_file = {row["file"]: row for row in imp_editor["impact"][0]["rows"]}
            self.assertIn("ui/test/shared/formEditor.spec.js", dep_by_file)
            self.assertEqual("refs", dep_by_file["ui/test/shared/formEditor.spec.js"]["via"])
            self.assertIn("test-resource", {x["way"] for x in dep_by_file["ui/test/shared/formEditor.spec.js"]["reasons"]})
            # Named <router-link :to="{ name: 'form-edit' }"> in TabsHost.vue must NOT pretend TabsHost imports/renders FormEditor.vue
            self.assertNotIn("ui/src/components/TabsHost.vue", dep_by_file)

            # Edit FormEditor.vue and verify `affected-tests --diff HEAD` selects formEditor.spec.js
            (repo / "ui/src/components/FormEditor.vue").write_text(
                files["ui/src/components/FormEditor.vue"].replace("form.active", "form.enabled"),
                encoding="utf-8",
            )
            aff_proc = _run_cli(repo, "affected-tests", "--diff", "HEAD", "--format", "json")
            self.assertEqual(0, aff_proc.returncode, aff_proc.stderr)
            aff_tests = json.loads(aff_proc.stdout)["tests"]
            self.assertIn("ui/test/shared/formEditor.spec.js", aff_tests)

            # 2. Distinct render / register / import locations in usages
            u_alpha = json.loads(_run_cli(repo, "usages", "ui/src/components/TabAlpha.vue::TabAlpha", "--json").stdout)["usages"]
            host_alpha = [(r["kind"], r["line"]) for r in u_alpha["rows"] if r["file"] == "ui/src/components/TabsHost.vue"]
            router_alpha = [(r["kind"], r["line"]) for r in u_alpha["rows"] if r["file"] == "ui/src/router/forms.js"]
            self.assertEqual([("render", 4), ("import", 9), ("register", 15)], host_alpha, u_alpha)
            self.assertEqual([("import", 1), ("reference", 4)], router_alpha, u_alpha)

            # Kebab-case <tab-beta /> at line 5 resolves to TabBeta with kind="render"
            u_beta = json.loads(_run_cli(repo, "usages", "ui/src/components/TabBeta.vue::TabBeta", "--json").stdout)["usages"]
            host_beta = [(r["kind"], r["line"]) for r in u_beta["rows"] if r["file"] == "ui/src/components/TabsHost.vue"]
            self.assertEqual([("render", 5), ("import", 10), ("register", 16)], host_beta, u_beta)

            # Imported-but-unused component has only `import`, no `register` and no `render`
            u_unused = json.loads(_run_cli(repo, "usages", "ui/src/components/UnusedBanner.vue::UnusedBanner", "--json").stdout)["usages"]
            host_unused = [(r["kind"], r["line"]) for r in u_unused["rows"] if r["file"] == "ui/src/components/TabsHost.vue"]
            self.assertEqual([("import", 11)], host_unused, u_unused)


if __name__ == "__main__":
    unittest.main()
