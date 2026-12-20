"""Closed-Loop Trace Overlay, Causal Defect Localization, and Twin Fidelity Calibration (Step 2).

Projects runtime traces (`trace.jsonl` emitted by `twin_sim.py` or compatible
runtime telemetry) back onto `.wingbox/system.sexp`:
  - Upserts observed edges with `:confidence "runtime"`, `:hits "<N>"`,
    `:last-status "OK|VIOLATED"`, and `:payload-schema "<keys-types>"`.
  - Localizes every `VIOLATED` invariant back to upstream routes and source
    files via `system_graph.trace_system`.
  - Calibrates twin fidelity against recorded real-world traces (`--real-trace`)
    using edge-set Jaccard overlap and numeric state MAE / max absolute error.
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import system_graph as sg  # noqa: E402


def read_trace_jsonl(trace_path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for raw in trace_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _infer_edge_kind(target: str, event_type: str) -> str:
    if target.startswith("external:"):
        return "calls-external"
    if target.startswith("route:"):
        return "calls-route"
    if target.startswith("table:"):
        return "writes-table"
    if target.startswith("queue:") or target.startswith("event:"):
        return "publishes"
    if event_type == "actuator_cmd":
        return "publishes"
    return "runtime-calls"


def _infer_node_kind(node_id: str) -> str:
    prefix = node_id.split(":", 1)[0]
    if prefix in ("route", "table", "event", "queue", "env", "external", "infra"):
        return prefix
    return "external"


def overlay_trace_onto_graph(
    sys_graph: sg.SystemGraph,
    code_graph: Any,
    trace_path: Path,
    *,
    write_path: Optional[Path] = None,
    real_trace_path: Optional[Path] = None,
) -> tuple[sg.SystemGraph, dict[str, Any]]:
    """Overlay `trace.jsonl` onto `sys_graph`, localize violations, and optionally calibrate."""
    records = read_trace_jsonl(trace_path)

    edge_hits: dict[tuple[str, str, str], int] = defaultdict(int)
    edge_status: dict[tuple[str, str, str], str] = {}
    edge_schema: dict[tuple[str, str, str], str] = {}
    violations: list[dict[str, Any]] = []
    twin_digest = ""

    for rec in records:
        if rec.get("event") == "twin_start" and rec.get("twinDigest"):
            twin_digest = str(rec["twinDigest"])
            continue

        src = str(rec.get("source", ""))
        tgt = str(rec.get("target", ""))
        if (not src or not tgt) and isinstance(rec.get("edge"), str) and "->" in rec["edge"]:
            src, tgt = rec["edge"].split("->", 1)

        ev_type = str(rec.get("event", ""))
        status = str(rec.get("status", "OK"))

        if src and tgt and ev_type in ("wire_exchange", "actuator_cmd", "plant_state"):
            kind = _infer_edge_kind(tgt, ev_type)
            key = (src, tgt, kind)
            # Avoid double-counting actuator_cmd + plant_state on the same tick
            if ev_type != "plant_state" or key not in edge_hits:
                edge_hits[key] += 1
            if edge_status.get(key) != "VIOLATED":
                edge_status[key] = status
            schema_fp = str(rec.get("payloadSchema", ""))
            if schema_fp:
                edge_schema[key] = schema_fp

        if status == "VIOLATED" and ev_type in ("wire_exchange", "plant_state"):
            violations.append(rec)

    # Merge runtime nodes & edges without erasing static edges
    nodes_by_id = {n.id: n for n in sys_graph.nodes}
    existing_edges = list(sys_graph.edges)
    # Remove previous runtime edges for same (source, target, kind) so re-overlays are idempotent
    runtime_keys = set(edge_hits.keys())
    kept_edges = [
        e
        for e in existing_edges
        if not (e.confidence == "runtime" and (e.source, e.target, e.kind) in runtime_keys)
    ]

    runtime_edges_added = 0
    for (src, tgt, kind), hits in sorted(edge_hits.items()):
        for nid in (src, tgt):
            if not nid.startswith("code:") and nid not in nodes_by_id:
                nodes_by_id[nid] = sg.SystemNode(id=nid, kind=_infer_node_kind(nid), attrs=())
        attrs: list[tuple[str, str]] = [
            ("hits", str(hits)),
            ("last-status", edge_status.get((src, tgt, kind), "OK")),
        ]
        if (src, tgt, kind) in edge_schema:
            attrs.append(("payload-schema", edge_schema[(src, tgt, kind)]))
        if twin_digest:
            attrs.append(("twin-digest", twin_digest[:16]))
        file_ref = src[5:] if src.startswith("code:") else ""
        kept_edges.append(
            sg.SystemEdge(
                source=src,
                target=tgt,
                kind=kind,
                file=file_ref,
                line=0,
                confidence="runtime",
                attrs=tuple(sorted(attrs)),
            )
        )
        runtime_edges_added += 1

    sorted_nodes = tuple(sorted(nodes_by_id.values(), key=lambda n: n.id))
    sorted_edges = tuple(
        sorted(
            set(kept_edges),
            key=lambda e: (e.source, e.kind, e.target, e.file, e.line, e.confidence),
        )
    )

    meta_dict = sys_graph.meta_dict()
    meta_dict["node-count"] = str(len(sorted_nodes))
    meta_dict["edge-count"] = str(len(sorted_edges))
    meta_dict["runtime-edges"] = str(sum(1 for e in sorted_edges if e.confidence == "runtime"))
    if twin_digest:
        meta_dict["last-twin-digest"] = twin_digest[:16]

    updated_graph = sg.SystemGraph(
        meta=tuple(sorted(meta_dict.items())),
        nodes=sorted_nodes,
        edges=sorted_edges,
    )

    if write_path is not None:
        sg.write_system_graph(updated_graph, write_path)

    # Causal defect localization for every VIOLATED record
    diagnoses: list[dict[str, Any]] = []
    for v in violations[:20]:
        src = str(v.get("source", ""))
        tgt = str(v.get("target", ""))
        if (not src or not tgt) and isinstance(v.get("edge"), str) and "->" in v["edge"]:
            src, tgt = v["edge"].split("->", 1)
        upstream_chains: list[dict[str, Any]] = []
        if src:
            tr = sg.trace_system(updated_graph, code_graph, src, direction="in", depth=3, max_paths=5)
            upstream_chains = tr.get("chains", [])
        diagnoses.append({
            "tick": v.get("tick", 0),
            "event": v.get("event", ""),
            "source": src,
            "target": tgt,
            "invariant": v.get("invariant", ""),
            "violations": v.get("violations", []),
            "state": v.get("state"),
            "upstreamChains": upstream_chains,
        })

    calibration: Optional[dict[str, Any]] = None
    if real_trace_path is not None:
        calibration = calibrate_twin_fidelity(real_trace_path, trace_path)

    report: dict[str, Any] = {
        "tracePath": str(trace_path),
        "twinDigest": twin_digest,
        "runtimeEdgesMerged": runtime_edges_added,
        "totalNodes": len(sorted_nodes),
        "totalEdges": len(sorted_edges),
        "violationCount": len(violations),
        "diagnoses": diagnoses,
        "calibration": calibration,
    }
    return (updated_graph, report)


def calibrate_twin_fidelity(real_trace_path: Path, sim_trace_path: Path) -> dict[str, Any]:
    """Measure numerical divergence between a real telemetry trace and a simulated twin trace."""
    real_recs = read_trace_jsonl(real_trace_path)
    sim_recs = read_trace_jsonl(sim_trace_path)

    real_edges = {
        str(r.get("edge", ""))
        for r in real_recs
        if r.get("edge") and r.get("event") in ("wire_exchange", "actuator_cmd", "plant_state")
    }
    sim_edges = {
        str(r.get("edge", ""))
        for r in sim_recs
        if r.get("edge") and r.get("event") in ("wire_exchange", "actuator_cmd", "plant_state")
    }
    union = real_edges | sim_edges
    edge_jaccard = round(len(real_edges & sim_edges) / len(union), 4) if union else 1.0

    # Compare numeric plant state trajectories aligned by tick
    real_by_tick: dict[int, dict[str, float]] = {}
    for r in real_recs:
        if r.get("event") == "plant_state" and isinstance(r.get("state"), dict):
            real_by_tick[int(r.get("tick", 0))] = {
                k: float(v) for k, v in r["state"].items() if isinstance(v, (int, float))
            }
    sim_by_tick: dict[int, dict[str, float]] = {}
    for r in sim_recs:
        if r.get("event") == "plant_state" and isinstance(r.get("state"), dict):
            sim_by_tick[int(r.get("tick", 0))] = {
                k: float(v) for k, v in r["state"].items() if isinstance(v, (int, float))
            }

    common_ticks = sorted(set(real_by_tick.keys()) & set(sim_by_tick.keys()))
    abs_errors: list[float] = []
    per_var_errors: dict[str, list[float]] = defaultdict(list)
    for t in common_ticks:
        r_st = real_by_tick[t]
        s_st = sim_by_tick[t]
        for k in sorted(set(r_st.keys()) & set(s_st.keys())):
            err = abs(r_st[k] - s_st[k])
            abs_errors.append(err)
            per_var_errors[k].append(err)

    mae = round(sum(abs_errors) / len(abs_errors), 6) if abs_errors else 0.0
    max_err = round(max(abs_errors), 6) if abs_errors else 0.0
    per_var_mae = {k: round(sum(vs) / len(vs), 6) for k, vs in sorted(per_var_errors.items())}

    return {
        "realTrace": str(real_trace_path),
        "simTrace": str(sim_trace_path),
        "edgeJaccard": edge_jaccard,
        "alignedTicks": len(common_ticks),
        "stateMae": mae,
        "stateMaxError": max_err,
        "perVariableMae": per_var_mae,
    }


def format_overlay_human(report: Mapping[str, Any]) -> str:
    lines = [
        f"System trace overlay complete ({report['runtimeEdgesMerged']} runtime edges merged)",
        f"  Graph totals: {report['totalNodes']} nodes, {report['totalEdges']} edges",
        f"  Violations: {report['violationCount']}",
    ]
    for d in report.get("diagnoses", []):
        lines.append(
            f"  [VIOLATED tick={d['tick']}] {d['source']} -> {d['target']} | invariant: {d['invariant']}"
        )
        for ch in d.get("upstreamChains", [])[:3]:
            arrow = " -> ".join(
                [ch["steps"][0]["source"]]
                + [f"-[{s['kind']}]-> {s['target']}" for s in ch["steps"]]
            )
            lines.append(f"    causal upstream: {arrow}")
    cal = report.get("calibration")
    if isinstance(cal, Mapping):
        lines.append(
            f"  Fidelity calibration: edgeJaccard={cal['edgeJaccard']}, "
            f"stateMae={cal['stateMae']}, stateMaxError={cal['stateMaxError']} (ticks={cal['alignedTicks']})"
        )
    return "\n".join(lines)
