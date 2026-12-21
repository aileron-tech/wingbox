"""map.html: the interactive map of a code graph, one file that works offline.

render_map() is pure. read_assets() is the only function that touches the disk:
it loads the page template and the bundled d3 build shipped inside the package.
"""
from __future__ import annotations

import html
import json
import os
import posixpath
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Sequence

from wingbox.overview import BLAST_RADIUS_DEPTH, LAYER_ORDER, Overview, ViolationInfo

_ASSETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
_MARKERS = ("__WINGBOX_TITLE__", "__WINGBOX_DATA__", "__WINGBOX_D3_LICENSE__", "__WINGBOX_D3__")
DEFAULT_MAX_SURFACE_NODES = 120
DEFAULT_MAX_SURFACE_LINKS = 600


@dataclass(frozen=True)
class MapAssets:
    template: str     # assets/map_template.html
    d3: str           # assets/d3.min.js (d3 v7, ISC license)
    d3_license: str   # assets/D3-LICENSE.txt


def read_assets() -> MapAssets:
    """Load the page template and d3 from the package."""
    def read(name: str) -> str:
        with open(os.path.join(_ASSETS_DIR, name), "r", encoding="utf-8") as handle:
            return handle.read()

    return MapAssets(
        template=read("map_template.html"),
        d3=read("d3.min.js"),
        d3_license=read("D3-LICENSE.txt"),
    )


def _label_text(style: str, rule: str) -> str:
    """What set the layer of a module: "layered: folder routes/ -> api"."""
    return f"{style}: {rule}" if style not in ("-", "") else rule


def _violation_text(violation: ViolationInfo) -> str:
    known = f"; listed in {violation.known}" if violation.known else ""
    return f"{violation.style}: {violation.rule}, {violation.reason}{known}"


READABLE_RADIUS = 0.05


def start_module(view: Overview) -> int:
    """The file the map opens on: the most depended-on file whose 2-hop radius stays under 5 % of the
    modules (a radius that paints half the graph says little); else the file with the widest radius."""
    total = len(view.modules)
    candidates = [(i, m) for i, m in enumerate(view.modules) if m.within_two_hops > 0 and m.layer != "test"]
    readable = [(i, m) for i, m in candidates if m.within_two_hops < READABLE_RADIUS * total]
    if readable:
        return min(readable, key=lambda item: (-item[1].fan_in, -item[1].within_two_hops, item[0]))[0]
    if candidates:
        return min(candidates, key=lambda item: (-item[1].within_two_hops, -item[1].fan_in, item[0]))[0]
    return -1


def _norm_rel(path: str) -> str:
    cleaned = path.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _route_matches(route_method: str, route_path: str, call_method: str, call_path: str) -> bool:
    if route_path != call_path:
        return False
    return route_method == call_method or route_method in ("ANY", "ALL") or call_method == "ANY"


def empty_surfaces_data() -> dict[str, object]:
    """Empty 3-surface payload used when a repo has no API/data surfaces or surfaces were not scanned."""
    return {
        "frontend": [],
        "backend": [],
        "data": [],
        "infra": [],
        "links": [],
        "summary": {
            "frontend": 0,
            "backend": 0,
            "data": 0,
            "frontendTotal": 0,
            "backendTotal": 0,
            "dataTotal": 0,
            "infraTotal": 0,
            "infra": 0,
            "links": 0,
            "matched": 0,
            "orphans": 0,
            "leaks": 0,
            "truncated": False,
        },
    }


def build_surfaces_data(
    inventory: Any,
    findings: Sequence[Any] = (),
    view: Overview | None = None,
    *,
    max_per_plane: int = DEFAULT_MAX_SURFACE_NODES,
    max_links: int = DEFAULT_MAX_SURFACE_LINKS,
) -> dict[str, object]:
    """Build the compact, bounded 3-surface JSON payload for map.html from extracted surfaces.

    Pure function: takes an extracted SurfaceInventory, SurfaceFinding sequence, and optional
    Overview (for module indices and 1-hop import edges between backend routes and data access).
    """
    fe_raw = tuple(getattr(inventory, "frontend_api", ()) or ())
    be_raw = tuple(getattr(inventory, "backend_api", ()) or ())
    da_raw = tuple(getattr(inventory, "data_access", ()) or ())

    # Index graph modules and 1-hop outgoing import edges by normalized relative file path.
    file_to_mod: dict[str, int] = {}
    file_imports: dict[str, set[str]] = defaultdict(set)
    if view is not None:
        id_to_file: dict[str, str] = {}
        for idx, mod in enumerate(view.modules):
            norm = _norm_rel(mod.file)
            file_to_mod.setdefault(norm, idx)
            id_to_file[mod.id] = norm
        for edge in view.edges:
            src_f = id_to_file.get(edge.source)
            tgt_f = id_to_file.get(edge.target)
            if src_f and tgt_f and src_f != tgt_f:
                file_imports[src_f].add(tgt_f)

    # Index SURF001 (orphan frontend call) and SURF003 (data-access leak) findings.
    surf001_exact: dict[tuple[str, int, str, str], Any] = {}
    surf001_loose: dict[tuple[str, str, str], Any] = {}
    surf003_findings: list[Any] = []
    for f in findings:
        code = getattr(f, "code", "")
        fpath = _norm_rel(getattr(f, "file", ""))
        fline = int(getattr(f, "line", 0) or 0)
        if code == "SURF001":
            method = getattr(f, "method", "")
            path = getattr(f, "path", "")
            surf001_exact.setdefault((fpath, fline, method, path), f)
            surf001_loose.setdefault((fpath, method, path), f)
        elif code == "SURF003":
            surf003_findings.append(f)

    # 1. Build Frontend API candidate nodes.
    fe_candidates: list[dict[str, Any]] = []
    for idx, call in enumerate(fe_raw):
        fpath = _norm_rel(call.file)
        fline = int(call.line)
        orphan_f = surf001_exact.get((fpath, fline, call.method, call.path)) or surf001_loose.get(
            (fpath, call.method, call.path)
        )
        node: dict[str, Any] = {
            "_orig": f"fe:{idx}",
            "label": f"{call.method} {call.path}",
            "method": call.method,
            "path": call.path,
            "file": fpath,
            "line": fline,
            "client": getattr(call, "client", ""),
            "service": getattr(call, "service", "root"),
            "orphan": orphan_f is not None,
            "module": file_to_mod.get(fpath, -1),
        }
        if orphan_f is not None:
            hint = getattr(orphan_f, "hint", "")
            if hint:
                node["hint"] = hint
            related = tuple(getattr(orphan_f, "related_routes", ()) or ())
            if related:
                node["related"] = list(related[:3])
        fe_candidates.append(node)

    # 2. Build Backend API candidate nodes.
    be_candidates: list[dict[str, Any]] = []
    for idx, route in enumerate(be_raw):
        fpath = _norm_rel(route.file)
        be_candidates.append({
            "_orig": f"be:{idx}",
            "label": f"{route.method} {route.path}",
            "method": route.method,
            "path": route.path,
            "file": fpath,
            "line": int(route.line),
            "framework": getattr(route, "framework", ""),
            "service": getattr(route, "service", "root"),
            "module": file_to_mod.get(fpath, -1),
        })

    # 3. Build deduplicated Data Access candidate nodes (tables/models first; SURF003 leaks preserved).
    non_fs = [d for d in da_raw if getattr(d, "kind", "") != "filesystem"]
    fs_entries = [d for d in da_raw if getattr(d, "kind", "") == "filesystem"]
    da_candidates: list[dict[str, Any]] = []
    matched_surf003: set[int] = set()

    # Map SURF003 findings by file and (file, line) / (file, lower target).
    leaks_by_file: dict[str, list[tuple[int, Any]]] = defaultdict(list)
    for f_idx, f in enumerate(surf003_findings):
        leaks_by_file[_norm_rel(getattr(f, "file", ""))].append((f_idx, f))

    grouped_non_fs: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for d in non_fs:
        svc = getattr(d, "service", "root")
        tgt = getattr(d, "target", "") or getattr(d, "raw_target", "")
        if tgt:
            grouped_non_fs[(svc, tgt)].append(d)

    for g_idx, ((svc, target), entries) in enumerate(sorted(grouped_non_fs.items())):
        # Prefer definition entry as representative, then earliest file:line.
        entries_sorted = sorted(
            entries,
            key=lambda e: (0 if getattr(e, "role", "") == "definition" else 1, _norm_rel(e.file), int(e.line)),
        )
        rep = entries_sorted[0]
        rep_file = _norm_rel(rep.file)
        all_files = {_norm_rel(e.file) for e in entries_sorted}
        locs: list[str] = []
        seen_locs: set[str] = set()
        for e in entries_sorted:
            loc = f"{_norm_rel(e.file)}:{int(e.line)}"
            if loc not in seen_locs:
                seen_locs.add(loc)
                locs.append(loc)
                if len(locs) >= 6:
                    break
        raw_label = getattr(rep, "raw_target", "") or target
        label = raw_label if (raw_label and len(raw_label) <= 42 and "\n" not in raw_label and " " not in raw_label) else target

        leak_finding = None
        for e in entries_sorted:
            ef = _norm_rel(e.file)
            eline = int(e.line)
            for f_idx, f in leaks_by_file.get(ef, ()):
                ftarget = (getattr(f, "target", "") or "").lower()
                fline = int(getattr(f, "line", 0) or 0)
                if fline == eline or (ftarget and (ftarget == target.lower() or ftarget == raw_label.lower())):
                    matched_surf003.add(f_idx)
                    if leak_finding is None:
                        leak_finding = f
        node = {
            "_orig": f"da:{g_idx}",
            "_files": all_files,
            "label": label,
            "target": target,
            "kind": getattr(rep, "kind", "query-table"),
            "role": getattr(rep, "role", "query"),
            "source": getattr(rep, "source", ""),
            "file": rep_file,
            "line": int(rep.line),
            "service": svc,
            "count": len(entries_sorted),
            "files": locs,
            "leak": leak_finding is not None,
            "module": file_to_mod.get(rep_file, -1),
        }
        if leak_finding is not None:
            node["leakReason"] = getattr(leak_finding, "message", "")
            hint = getattr(leak_finding, "hint", "")
            if hint:
                node["hint"] = hint
            layer = getattr(leak_finding, "layer", "")
            if layer:
                node["layer"] = layer
        da_candidates.append(node)

    # Preserve any unmatched SURF003 data-access leak findings as explicit data nodes.
    for f_idx, f in enumerate(surf003_findings):
        if f_idx in matched_surf003:
            continue
        fpath = _norm_rel(getattr(f, "file", ""))
        fline = int(getattr(f, "line", 0) or 0)
        cap = getattr(f, "capability", "") or "data-access"
        ftarget = getattr(f, "target", "") or cap
        short_label = ftarget if (len(ftarget) <= 34 and "\n" not in ftarget and " " not in ftarget) else f"{cap} ({os.path.basename(fpath)})"
        da_candidates.append({
            "_orig": f"da:leak:{f_idx}",
            "_files": {fpath},
            "label": short_label,
            "target": cap,
            "kind": "filesystem" if cap == "filesystem" else "orm-query",
            "role": "io" if cap == "filesystem" else "query",
            "source": cap,
            "file": fpath,
            "line": fline,
            "service": getattr(f, "service", "root") or "root",
            "count": 1,
            "files": [f"{fpath}:{fline}"],
            "leak": True,
            "leakReason": getattr(f, "message", ""),
            "hint": getattr(f, "hint", ""),
            "layer": getattr(f, "layer", ""),
            "module": file_to_mod.get(fpath, -1),
        })

    # Include filesystem I/O nodes only when the repo already has an API surface (and no DB tables),
    # so non-API repos like libraries/CLIs cleanly report 0 surfaces and activate 3D Layers.
    if not da_candidates and (fe_candidates or be_candidates) and fs_entries:
        fs_by_file: dict[str, list[Any]] = defaultdict(list)
        for d in fs_entries:
            fs_by_file[_norm_rel(d.file)].append(d)
        for f_idx, (fpath, entries) in enumerate(sorted(fs_by_file.items())):
            rep = min(entries, key=lambda e: int(e.line))
            da_candidates.append({
                "_orig": f"da:fs:{f_idx}",
                "_files": {fpath},
                "label": f"fs:{os.path.basename(fpath)}",
                "target": "filesystem",
                "kind": "filesystem",
                "role": "io",
                "source": "filesystem",
                "file": fpath,
                "line": int(rep.line),
                "service": getattr(rep, "service", "root"),
                "count": len(entries),
                "files": [f"{fpath}:{int(rep.line)}"],
                "leak": False,
                "module": file_to_mod.get(fpath, -1),
            })

    # 4. Build cross-surface edges before bounding so connected nodes get prioritized.
    raw_links: list[dict[str, Any]] = []
    linked_ids: set[str] = set()
    matched_fe_ids: set[str] = set()

    # 4a. Frontend -> Backend matched contracts.
    be_by_path: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for be in be_candidates:
        be_by_path[be["path"]].append(be)

    for fe in fe_candidates:
        for be in be_by_path.get(fe["path"], ()):
            if _route_matches(be["method"], be["path"], fe["method"], fe["path"]):
                raw_links.append({
                    "from": fe["_orig"],
                    "to": be["_orig"],
                    "kind": "fe-be",
                    "status": "ok",
                    "via": "contract",
                })
                linked_ids.add(fe["_orig"])
                linked_ids.add(be["_orig"])
                matched_fe_ids.add(fe["_orig"])

    # 4b. Backend -> Data via same-file or 1-hop graph import.
    da_by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for da in da_candidates:
        for fpath in da["_files"]:
            da_by_file[fpath].append(da)

    seen_be_da: dict[tuple[str, str], dict[str, Any]] = {}
    for be in be_candidates:
        bf = be["file"]
        for da in da_by_file.get(bf, ()):
            key = (be["_orig"], da["_orig"])
            edge = {
                "from": be["_orig"],
                "to": da["_orig"],
                "kind": "be-da",
                "status": "leak" if da["leak"] else "ok",
                "via": "same-file",
            }
            seen_be_da[key] = edge
            linked_ids.add(be["_orig"])
            linked_ids.add(da["_orig"])
        for imp_f in sorted(file_imports.get(bf, ())):
            for da in da_by_file.get(imp_f, ()):
                key = (be["_orig"], da["_orig"])
                if key in seen_be_da:
                    continue
                edge = {
                    "from": be["_orig"],
                    "to": da["_orig"],
                    "kind": "be-da",
                    "status": "leak" if da["leak"] else "ok",
                    "via": "1-hop",
                }
                seen_be_da[key] = edge
                linked_ids.add(be["_orig"])
                linked_ids.add(da["_orig"])
    raw_links.extend(seen_be_da.values())

    # 4c. Frontend -> Data direct access / leak edges (same-file or 1-hop into leaked data).
    seen_fe_da: set[tuple[str, str]] = set()
    for fe in fe_candidates:
        ff = fe["file"]
        for da in da_by_file.get(ff, ()):
            key = (fe["_orig"], da["_orig"])
            if key not in seen_fe_da:
                seen_fe_da.add(key)
                raw_links.append({
                    "from": fe["_orig"],
                    "to": da["_orig"],
                    "kind": "fe-da",
                    "status": "leak" if da["leak"] else "ok",
                    "via": "same-file",
                })
                linked_ids.add(fe["_orig"])
                linked_ids.add(da["_orig"])
        for imp_f in sorted(file_imports.get(ff, ())):
            for da in da_by_file.get(imp_f, ()):
                if not da["leak"]:
                    continue
                key = (fe["_orig"], da["_orig"])
                if key not in seen_fe_da:
                    seen_fe_da.add(key)
                    raw_links.append({
                        "from": fe["_orig"],
                        "to": da["_orig"],
                        "kind": "fe-da",
                        "status": "leak",
                        "via": "1-hop",
                    })
                    linked_ids.add(fe["_orig"])
                    linked_ids.add(da["_orig"])

    # 5. Bound each plane deterministically (issues and linked nodes first).
    total_fe = len(fe_candidates)
    total_be = len(be_candidates)
    total_da = len(da_candidates)
    total_orphans = sum(1 for n in fe_candidates if n["orphan"])
    total_leaks = len(surf003_findings)

    fe_sorted = sorted(
        fe_candidates,
        key=lambda n: (0 if n["orphan"] else 1, 0 if n["_orig"] in linked_ids else 1, n["path"], n["method"], n["file"], n["line"]),
    )[:max_per_plane]
    be_sorted = sorted(
        be_candidates,
        key=lambda n: (0 if n["_orig"] in linked_ids else 1, n["path"], n["method"], n["file"], n["line"]),
    )[:max_per_plane]
    da_sorted = sorted(
        da_candidates,
        key=lambda n: (0 if n["leak"] else 1, 0 if n["_orig"] in linked_ids else 1, -int(n["count"]), n["label"], n["file"], n["line"]),
    )[:max_per_plane]

    id_remap: dict[str, str] = {}
    fe_out: list[dict[str, Any]] = []
    for idx, n in enumerate(fe_sorted):
        new_id = f"fe:{idx}"
        id_remap[n["_orig"]] = new_id
        clean = {k: v for k, v in n.items() if not k.startswith("_")}
        clean["id"] = new_id
        fe_out.append(clean)

    be_out: list[dict[str, Any]] = []
    for idx, n in enumerate(be_sorted):
        new_id = f"be:{idx}"
        id_remap[n["_orig"]] = new_id
        clean = {k: v for k, v in n.items() if not k.startswith("_")}
        clean["id"] = new_id
        be_out.append(clean)

    da_out: list[dict[str, Any]] = []
    for idx, n in enumerate(da_sorted):
        new_id = f"da:{idx}"
        id_remap[n["_orig"]] = new_id
        clean = {k: v for k, v in n.items() if not k.startswith("_")}
        clean["id"] = new_id
        da_out.append(clean)

    resources = getattr(inventory, "infra", ())
    infra_out = []
    for i, entry in enumerate(resources[:max_per_plane]):
        key = f"infra:{i}"
        id_remap[key] = key
        infra_out.append({"id": key, "label": f"{entry.kind} / {entry.name}", "source": entry.kind,
                          "service": entry.service, "file": entry.file, "line": entry.line,
                          "module": file_to_mod.get(entry.file, -1), "target": entry.name,
                          "kind": entry.kind, "count": 1})
    final_stage = {entry.file: entry for entry in resources if entry.kind == "stage"}
    for i, src in enumerate(resources[:max_per_plane]):
        builds = {posixpath.normpath(posixpath.join(posixpath.dirname(src.file), path))
                  for path in src.paths} if src.kind == "compose" else set()
        for j, dst in enumerate(resources[:max_per_plane]):
            if i == j:
                continue
            local = src.file == dst.file and dst.key and dst.key in src.depends_on
            if src.kind == "compose":
                imported = dst.file in builds and final_stage.get(dst.file) == dst
            else:
                imported = dst.file in file_imports.get(src.file, ()) and (
                    dst.key in src.depends_on or bool(src.paths))
            if local or imported:
                raw_links.append({"from": f"infra:{i}", "to": f"infra:{j}", "kind": "infra",
                                  "status": "ok", "via": src.kind})

    # Remap and bound links.
    links_out: list[dict[str, Any]] = []
    seen_link_keys: set[tuple[str, str, str]] = set()
    for link in sorted(
        raw_links,
        key=lambda e: (0 if e["status"] == "leak" else 1, 0 if e["kind"] == "fe-be" else 1, e["from"], e["to"]),
    ):
        src = id_remap.get(link["from"])
        tgt = id_remap.get(link["to"])
        if not src or not tgt:
            continue
        lkey = (src, tgt, link["kind"])
        if lkey in seen_link_keys:
            continue
        seen_link_keys.add(lkey)
        links_out.append({
            "from": src,
            "to": tgt,
            "kind": link["kind"],
            "status": link["status"],
            "via": link["via"],
        })
        if len(links_out) >= max_links:
            break

    truncated = (
        len(fe_out) < total_fe
        or len(be_out) < total_be
        or len(da_out) < total_da
        or len(infra_out) < len(resources)
        or len(links_out) < len(raw_links)
    )
    return {
        "frontend": fe_out,
        "backend": be_out,
        "data": da_out,
        "infra": infra_out,
        "links": links_out,
        "summary": {
            "frontend": len(fe_out),
            "backend": len(be_out),
            "data": len(da_out),
            "infra": len(infra_out),
            "infraTotal": len(resources),
            "frontendTotal": total_fe,
            "backendTotal": total_be,
            "dataTotal": total_da,
            "links": len(links_out),
            "matched": len(matched_fe_ids),
            "orphans": total_orphans,
            "leaks": total_leaks,
            "truncated": truncated,
        },
    }


def map_data(
    view: Overview,
    generated: str,
    tool_version: str,
    surfaces: dict[str, object] | None = None,
) -> dict[str, object]:
    """The graph as the page reads it: modules by position, edges as index pairs."""
    position = {module.id: index for index, module in enumerate(view.modules)}
    layers = list(LAYER_ORDER) + sorted({module.layer for module in view.modules} - set(LAYER_ORDER))
    reasons = sorted({_violation_text(violation) for violation in view.violations})
    label_rules = sorted({_label_text(module.style, module.rule) for module in view.modules})
    return {
        "project": view.project,
        "generated": generated,
        "version": tool_version,
        "depth": BLAST_RADIUS_DEPTH,
        "start": start_module(view),
        "layers": layers,
        "layerCounts": [[layer, count] for layer, count in view.layers],
        "rules": [list(rule) for rule in view.boundary_rules],
        "candidates": view.violation_candidates,
        "typeOnly": len({(item.source, item.target) for item in view.type_only_crossings}),
        "placed": [view.placed_by_path, view.placed_by_role, view.unplaced],
        "ruleReasons": reasons,
        "labelRules": label_rules,
        "parts": [[part.path, part.style, part.state, part.origin, part.level] for part in view.parts],
        "advice": [[item.kind, item.target, item.reason, item.style, item.rule, item.evidence] for item in view.advice],
        "modules": [
            {
                "file": module.file,
                "lang": module.lang,
                "layer": layers.index(module.layer),
                "in": module.fan_in,
                "out": module.fan_out,
                "reach": module.within_two_hops,
                "rule": label_rules.index(_label_text(module.style, module.rule)),
            }
            for module in view.modules
        ],
        "edges": [[position[edge.source], position[edge.target]] for edge in view.edges],
        "violations": [
            [position[violation.source], position[violation.target], reasons.index(_violation_text(violation))]
            for violation in view.violations
        ],
        "surfaces": surfaces if surfaces is not None else empty_surfaces_data(),
    }


def _json_for_script(value: object) -> str:
    """JSON that cannot close its <script> element or open a comment."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return (
        text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    )


def _fill(template: str, values: dict[str, str]) -> str:
    """Replace each marker once, without rescanning the inserted text."""
    spans = sorted((template.index(marker), marker) for marker in _MARKERS)
    parts: list[str] = []
    cursor = 0
    for start, marker in spans:
        parts.append(template[cursor:start])
        parts.append(values[marker])
        cursor = start + len(marker)
    parts.append(template[cursor:])
    return "".join(parts)


def render_map(
    view: Overview,
    generated: str,
    tool_version: str,
    assets: MapAssets,
    surfaces: dict[str, object] | None = None,
) -> str:
    """The whole page: styles, data, d3 and the map code in one HTML file."""
    return _fill(
        assets.template,
        {
            "__WINGBOX_TITLE__": html.escape(view.project),
            "__WINGBOX_DATA__": _json_for_script(map_data(view, generated, tool_version, surfaces=surfaces)),
            "__WINGBOX_D3_LICENSE__": "d3 (https://d3js.org) is embedded below under the ISC license:\n\n"
            + assets.d3_license.strip().replace("--", "- -"),
            "__WINGBOX_D3__": assets.d3.replace("</script", "<\\/script"),
        },
    )
