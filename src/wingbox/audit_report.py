"""The Executive Audit Report of `wingbox audit`: one self-contained HTML page.

Pure: a summary dictionary in, text out. The page has no script, loads nothing from a network (styles are inline;
the map is a sibling file shown in a frame) and prints on one or two pages.
"""
from __future__ import annotations

from html import escape
from typing import Any, Mapping, Optional

_STYLE = """
:root { color-scheme: light dark; --bg:#fff; --fg:#1b1f24; --muted:#59636e; --line:#d0d7de; --soft:#f6f8fa;
  --bad:#b42318; --warn:#9a6700; --ok:#1a7f37; --accent:#0b5cad; }
@media (prefers-color-scheme: dark) { :root { --bg:#0d1117; --fg:#e6edf3; --muted:#9198a1; --line:#30363d;
  --soft:#161b22; --bad:#ff7b72; --warn:#d29922; --ok:#3fb950; --accent:#58a6ff; } }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--fg); font:15px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 1080px; margin: 0 auto; padding: 32px 24px 64px; }
h1 { font-size: 26px; margin: 0 0 4px; }
h2 { font-size: 18px; margin: 36px 0 8px; padding-bottom: 6px; border-bottom: 1px solid var(--line); }
p, li { max-width: 78ch; }
.meta { color: var(--muted); font-size: 13px; }
.cards { display:grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px; margin: 20px 0; }
.card { border:1px solid var(--line); border-radius: 8px; padding: 12px 14px; background: var(--soft); }
.card b { display:block; font-size: 24px; line-height: 1.2; }
.card span { color: var(--muted); font-size: 13px; }
table { width:100%; border-collapse: collapse; font-size: 13.5px; margin: 8px 0; }
th, td { text-align:left; padding: 6px 8px; border-bottom: 1px solid var(--line); vertical-align: top; }
th { color: var(--muted); font-weight: 600; }
td.n, th.n { text-align:right; font-variant-numeric: tabular-nums; }
code, .path { font-family: ui-monospace, "SF Mono", Menlo, Consolas, monospace; font-size: 12.5px; overflow-wrap: anywhere; }
.bad { color: var(--bad); } .warn { color: var(--warn); } .ok { color: var(--ok); }
.note { border-left: 3px solid var(--line); padding: 4px 12px; color: var(--muted); font-size: 13px; }
iframe { width:100%; height: 560px; border:1px solid var(--line); border-radius: 8px; background: var(--soft); }
.files a { color: var(--accent); }
@media print { iframe { display:none; } main { padding: 0; } }
"""


def _text(value: Any) -> str:
    return escape(str(value), quote=True)


def _number(value: Any) -> str:
    return f"{int(value):,}"


def _share(value: Optional[float]) -> str:
    return "n/a" if value is None else f"{round(100 * float(value))}%"


def _table(headers: list[tuple[str, bool]], rows: list[list[str]]) -> str:
    head = "".join(f'<th class="n">{_text(name)}</th>' if numeric else f"<th>{_text(name)}</th>" for name, numeric in headers)
    body = ""
    for row in rows:
        cells = "".join(
            f'<td class="n">{cell}</td>' if headers[index][1] else f"<td>{cell}</td>" for index, cell in enumerate(row)
        )
        body += f"<tr>{cells}</tr>"
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _card(value: str, label: str, tone: str = "") -> str:
    return f'<div class="card"><b class="{tone}">{value}</b><span>{_text(label)}</span></div>'


def _gate_section(gate: Mapping[str, Any]) -> str:
    if not gate:
        return '<p class="note">The gate did not run; see the notes at the end of the page.</p>'
    rows = []
    for family in gate.get("families", []):
        if not family.get("ran"):
            rows.append([f"<code>{_text(family['family'])}</code>", '<span class="meta">not run</span>', "", "", "", ""])
            continue
        rules = ", ".join(f"{_text(rule)} x{_number(count)}" for rule, count in family.get("top_rules", []))
        tone = "bad" if family["error"] else ("warn" if family["warning"] else "ok")
        rows.append([
            f"<code>{_text(family['family'])}</code>",
            f'<span class="{tone}">{"findings" if family["findings"] else "clean"}</span>',
            _number(family["error"]), _number(family["warning"]), _number(family["info"]), rules or "-",
        ])
    perf = gate.get("perf", {})
    perf_total = sum(int(count) for count in perf.values())
    perf_rules = ", ".join(f"{_text(rule)} x{_number(count)}" for rule, count in perf.items() if count)
    rows.append([
        "<code>PERF</code> (rules of <code>quality</code>)",
        f'<span class="{"warn" if perf_total else "ok"}">{"findings" if perf_total else "clean"}</span>',
        "0", _number(perf_total), "0", perf_rules or "-",
    ])
    table = _table(
        [("Family", False), ("Result", False), ("Errors", True), ("Warnings", True), ("Info", True), ("Most frequent rules", False)],
        rows,
    )
    notes = "".join(f'<p class="note">types: {_text(note)}</p>' for note in gate.get("types_notes", []))
    return table + notes + f'<p class="meta">{_number(gate.get("checked_files", 0))} files checked; raw findings are in <a href="gate.json">gate.json</a>.</p>'


def _blast_section(rows: list[Mapping[str, Any]]) -> str:
    if not rows:
        return '<p class="note">The graph holds no module that other modules depend on.</p>'
    table_rows = [
        [
            f'<span class="path">{_text(row["file"])}</span>', _text(row["layer"]), _number(row["direct"]),
            _number(row["within_two_hops"]), _number(row["dependent_tests"]),
        ]
        for row in rows
    ]
    return _table(
        [("File", False), ("Layer", False), ("Direct dependents", True), ("Reached within 2 hops", True), ("Dependent test files", True)],
        table_rows,
    )


def _hot_spot_section(hot_spots: Mapping[str, Any]) -> str:
    items = hot_spots.get("items", [])
    if not items:
        return '<p class="note">No history was available, or the recent commits touch no source file of the graph.</p>'
    rows = []
    for item in items:
        symbols, missing = int(item["symbols"]), int(item["uncovered_symbols"])
        tone = "bad" if symbols and missing * 2 >= symbols else ("warn" if missing else "ok")
        names = ", ".join(_text(name) for name in item.get("uncovered_names", []))
        rows.append([
            f'<span class="path">{_text(item["file"])}</span>', _number(item["changes"]), _number(symbols),
            f'<span class="{tone}">{_number(missing)}</span>', names or "-",
        ])
    table = _table(
        [("File", False), ("Commits", True), ("Symbols", True), ("Without a covering test", True), ("First uncovered symbols", False)],
        rows,
    )
    return table + (
        f'<p class="meta">The {_number(hot_spots.get("commits_scanned", 0))} most recent commits without merges. '
        "Coverage is static: a symbol counts as covered when a test file reaches it through the code graph.</p>"
    )


def _ci_section(ci: Mapping[str, Any]) -> str:
    if not ci or not ci.get("commits_sampled"):
        return '<p class="note">No estimate: the project has no history, no test files, or no recent commit touches a source file.</p>'
    lines = [
        f'<p>For the last {_number(ci["commits_sampled"])} commits that changed source files, selecting the affected tests '
        f'runs on average <b>{_number(round(ci["mean_selected_tests"]))}</b> of <b>{_number(ci["total_tests"])}</b> test files '
        f'({_share(ci["mean_selected_share"])}). The saving is <b>{_share(ci["mean_saved_share"])}</b> of the test files per run.</p>'
    ]
    if ci.get("saved_minutes_per_run") is not None:
        lines.append(
            f'<p>With a full suite of {_text(ci["ci_minutes_full_suite"])} minutes this saves about '
            f'<b>{_text(ci["saved_minutes_per_run"])} minutes</b> per run.</p>'
        )
    rows = [
        [_text(row["commit"]), _text(row["subject"]), _number(row["changed_files"]), _number(row["selected_tests"]), _share(row["selected_share"])]
        for row in ci["rows"]
    ]
    table = _table([("Commit", False), ("Subject", False), ("Files", True), ("Tests selected", True), ("Share", True)], rows)
    return "".join(lines) + table + f'<p class="meta">{_text(ci["assumption"])}</p>'


def _summary_sentences(summary: Mapping[str, Any]) -> str:
    graph, gate, ci = summary["graph"], summary.get("gate", {}), summary.get("ci_savings", {})
    items = [
        f'Wingbox parsed {_number(graph.get("modules", 0))} modules ({_number(graph.get("test_modules", 0))} of them test files) '
        f'in {_text(", ".join(name for name, _ in graph.get("languages", [])[:4]) or "no supported language")}.'
    ]
    if gate:
        errors = sum(int(f["error"]) for f in gate["families"])
        items.append(
            f'The gate reports {_number(gate["total_findings"])} findings, {_number(errors)} of them errors, '
            f'across {_number(len(gate["checks_run"]))} families.'
        )
    blast = summary.get("blast_radius", [])
    if blast:
        items.append(
            f'A change to <code>{_text(blast[0]["file"])}</code> reaches {_number(blast[0]["within_two_hops"])} modules within two hops.'
        )
    if ci and ci.get("commits_sampled"):
        items.append(f'Affected-test selection leaves {_share(ci["mean_saved_share"])} of the test files out of a typical run.')
    return "<ul>" + "".join(f"<li>{item}</li>" for item in items) + "</ul>"


def render_index(summary: Mapping[str, Any]) -> str:
    """The text of index.html for the summary written to audit-summary.json."""
    gate, ci, graph = summary.get("gate", {}), summary.get("ci_savings", {}), summary["graph"]
    errors = sum(int(f["error"]) for f in gate.get("families", []))
    blast = summary.get("blast_radius", [])
    cards = "".join([
        _card(_number(graph.get("modules", 0)), "modules in the code graph"),
        _card(_number(gate.get("total_findings", 0)), "gate findings", "bad" if errors else "warn" if gate.get("total_findings") else "ok"),
        _card(_number(blast[0]["within_two_hops"]) if blast else "0", "modules reached by the widest change"),
        _card(_share(ci.get("mean_saved_share")) if ci else "n/a", "test files saved by affected-test selection"),
    ])
    errors_list = "".join(f"<li>{_text(item)}</li>" for item in summary.get("errors", []))
    notes = f"<h2>Notes</h2><ul>{errors_list}</ul>" if errors_list else ""
    revision = f" at revision <code>{_text(summary['revision'])}</code>" if summary.get("revision") else ""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Wingbox Executive Audit Report - {_text(summary["project"])}</title>
<style>{_STYLE}</style>
</head>
<body>
<main>
<h1>Executive Audit Report</h1>
<p class="meta">{_text(summary["project"])}{revision} &middot; Wingbox {_text(summary["wingbox_version"])} &middot; {_text(summary["generated"])}</p>
<div class="cards">{cards}</div>
{_summary_sentences(summary)}
<h2>Quality gate by family</h2>
{_gate_section(gate)}
<h2>Top 10 blast radius</h2>
<p>The modules whose change reaches the most other modules. Review and test these first.</p>
{_blast_section(blast)}
<h2>Hot spots and coverage gaps</h2>
<p>Files changed most often in the recent history, with the symbols no test reaches.</p>
{_hot_spot_section(summary.get("hot_spots", {}))}
<h2>Estimated CI saving</h2>
{_ci_section(ci)}
<h2>Architecture map</h2>
<iframe src="map.html?theme=auto&amp;embed=1" title="Wingbox architecture map" loading="lazy"></iframe>
<p class="meta"><a href="map.html">Open the map in a full window</a></p>
<h2>How this report was made</h2>
<p>The audit read a private copy of the sources. The audited folder was mounted or opened read-only and nothing was written
to it. No network was used; the page and the map contain no external resource. Results come from a static code graph, so
runtime behavior, reflection and generated code can add dependencies the graph does not show.</p>
<p class="files">Files: <a href="index.html">index.html</a>, <a href="map.html">map.html</a>, <a href="gate.json">gate.json</a>,
<a href="audit-summary.json">audit-summary.json</a>.</p>
{notes}
</main>
</body>
</html>
"""
