"""The Executive Audit Report of `wingbox audit`: one self-contained HTML page.

Pure: a summary dictionary in, text out. The page has no script, loads nothing from a network (styles are inline;
the map is a sibling file shown in a frame), works in light and dark mode, and prints cleanly.
"""
from __future__ import annotations

from html import escape
from typing import Any, Mapping, Optional

_STYLE = """
:root { color-scheme: light dark; --bg:#ffffff; --fg:#14181f; --muted:#57606a; --line:#d8dee4; --soft:#f6f8fa;
  --bar-bg:#e6ecf1; --bad:#b42318; --warn:#9a6700; --ok:#1a7f37; --accent:#0b5cad; --code-bg:#eef2f6; }
@media (prefers-color-scheme: dark) { :root { --bg:#0b1017; --fg:#e6edf3; --muted:#8f9aa6; --line:#27313d;
  --soft:#131a24; --bar-bg:#1f2a37; --bad:#ff7b72; --warn:#e3b341; --ok:#3fb950; --accent:#58a6ff; --code-bg:#1a222d; } }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--fg); font:14.5px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 1120px; margin: 0 auto; padding: 36px 24px 64px; }
header { border-bottom: 1px solid var(--line); padding-bottom: 18px; margin-bottom: 22px; }
.eyebrow { color: var(--accent); font-size: 11.5px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; margin: 0 0 6px; }
h1 { font-size: 28px; line-height: 1.2; margin: 0 0 6px; letter-spacing: -.015em; }
h2 { font-size: 18px; margin: 38px 0 6px; padding-bottom: 6px; border-bottom: 1px solid var(--line); letter-spacing: -.01em; }
p, li { max-width: 82ch; }
.sub { color: var(--muted); font-size: 13.5px; margin: 4px 0 10px; }
.meta { color: var(--muted); font-size: 13px; margin: 0; }
.cards { display:grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; margin: 18px 0 16px; }
.card { border:1px solid var(--line); border-top: 3px solid var(--accent); border-radius: 8px; padding: 14px 16px; background: var(--soft); }
.card.t-bad { border-top-color: var(--bad); } .card.t-warn { border-top-color: var(--warn); } .card.t-ok { border-top-color: var(--ok); }
.card b { display:block; font-size: 28px; line-height: 1.15; font-variant-numeric: tabular-nums; }
.card span { display:block; color: var(--muted); font-size: 12.5px; margin-top: 4px; }
.card small { display:block; color: var(--fg); font-size: 12px; margin-top: 6px; }
.tldr { margin: 14px 0 0; padding: 12px 16px 12px 32px; background: var(--soft); border: 1px solid var(--line); border-radius: 8px; }
.tldr li { margin: 4px 0; }
.table-wrap { overflow-x: auto; margin: 8px 0; border: 1px solid var(--line); border-radius: 8px; }
table { width:100%; border-collapse: collapse; font-size: 13px; }
th, td { text-align:left; padding: 8px 10px; border-bottom: 1px solid var(--line); vertical-align: top; }
tbody tr:last-child td { border-bottom: none; }
th { background: var(--soft); color: var(--muted); font-weight: 600; font-size: 12px; text-transform: uppercase; letter-spacing: .03em; white-space: nowrap; }
td.n, th.n { text-align:right; font-variant-numeric: tabular-nums; white-space: nowrap; }
td.file, td.cmd { white-space: nowrap; }
code, .path { font-family: ui-monospace, "SF Mono", Menlo, Consolas, monospace; font-size: 12px; }
.path { color: var(--fg); }
.chip { display: inline-block; padding: 1px 6px; border-radius: 4px; background: var(--code-bg); font-family: ui-monospace, "SF Mono", Menlo, Consolas, monospace; font-size: 11.5px; margin: 1px 4px 1px 0; white-space: nowrap; }
.sev { display: inline-block; padding: 1px 7px; border-radius: 999px; font-size: 11.5px; font-weight: 600; white-space: nowrap; }
.sev-ok { color: var(--ok); background: color-mix(in srgb, var(--ok) 12%, transparent); }
.sev-warn { color: var(--warn); background: color-mix(in srgb, var(--warn) 14%, transparent); }
.sev-bad { color: var(--bad); background: color-mix(in srgb, var(--bad) 14%, transparent); }
.sev-muted { color: var(--muted); background: var(--code-bg); }
.bad { color: var(--bad); } .warn { color: var(--warn); } .ok { color: var(--ok); }
.bar { display: inline-block; vertical-align: middle; width: 96px; height: 7px; border-radius: 4px; background: var(--bar-bg); overflow: hidden; margin-right: 6px; }
.bar-lg { width: 100%; height: 14px; border-radius: 6px; background: var(--ok); overflow: hidden; margin: 10px 0 6px; }
.bar > i, .bar-lg > i { display: block; height: 100%; background: var(--accent); }
.bar > i.bad { background: var(--bad); } .bar > i.warn { background: var(--warn); } .bar > i.ok { background: var(--ok); }
.bar-lg > i.run { background: var(--accent); }
.bar-cell { white-space: nowrap; }
.legend { display: flex; gap: 16px; font-size: 12px; color: var(--muted); margin-bottom: 10px; }
.legend i { display: inline-block; width: 10px; height: 10px; border-radius: 2px; vertical-align: -1px; margin-right: 5px; }
.rule-desc { color: var(--muted); font-size: 12px; display: block; margin-top: 2px; }
.note { border-left: 3px solid var(--line); padding: 6px 12px; color: var(--muted); font-size: 12.5px; margin: 10px 0; background: var(--soft); border-radius: 0 6px 6px 0; }
pre.cmds { background: var(--soft); border: 1px solid var(--line); border-radius: 8px; padding: 12px 14px; overflow-x: auto; font: 12px/1.6 ui-monospace, "SF Mono", Menlo, Consolas, monospace; margin: 8px 0; }
iframe { width:100%; height: 620px; border:1px solid var(--line); border-radius: 8px; background: var(--soft); }
.files a { color: var(--accent); }
.badges { display:flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
.badge { font-size: 11.5px; padding: 2px 8px; border-radius: 999px; border: 1px solid var(--line); background: var(--soft); color: var(--muted); }
@media print { iframe { display:none; } main { padding: 0; } .table-wrap { overflow: visible; } td.file, td.cmd { white-space: normal; overflow-wrap: anywhere; } }
"""


def _text(value: Any) -> str:
    return escape(str(value), quote=True)


def _number(value: Any) -> str:
    return f"{int(value):,}"


def _share(value: Optional[float]) -> str:
    return "n/a" if value is None else f"{round(100 * float(value))}%"


def _pct(value: float, whole: float) -> float:
    if whole <= 0:
        return 0.0
    return max(0.0, min(100.0, 100.0 * value / whole))


def _bar(pct: float, tone: str = "") -> str:
    cls = f' class="{tone}"' if tone else ""
    return f'<span class="bar"><i{cls} style="width:{pct:.1f}%"></i></span>'


def _pill(label: str, tone: str) -> str:
    return f'<span class="sev sev-{tone}">{_text(label)}</span>'


def _table(headers: list[tuple[str, str]], rows: list[list[str]]) -> str:
    head = "".join(f'<th class="{cls}">{_text(name)}</th>' if cls else f"<th>{_text(name)}</th>" for name, cls in headers)
    body = ""
    for row in rows:
        cells = "".join(
            f'<td class="{headers[index][1]}">{cell}</td>' if headers[index][1] else f"<td>{cell}</td>"
            for index, cell in enumerate(row)
        )
        body += f"<tr>{cells}</tr>"
    return f'<div class="table-wrap"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def _card(value: str, label: str, tone: str = "", detail: str = "") -> str:
    cls = f"card t-{tone}" if tone else "card"
    extra = f"<small>{detail}</small>" if detail else ""
    return f'<div class="{cls}"><b>{value}</b><span>{_text(label)}</span>{extra}</div>'


def _priority_section(rows: list[Mapping[str, Any]]) -> str:
    if not rows:
        return '<p class="note">No ranked production files were found in the graph.</p>'
    table_rows = []
    for row in rows:
        reasons = []
        if int(row.get("commits", 0)):
            n_commits = int(row["commits"])
            reasons.append(f"{_number(n_commits)} {'commit' if n_commits == 1 else 'commits'}")
        if int(row.get("within_two_hops", 0)):
            reasons.append(f"{_number(row['within_two_hops'])} reached")
        if int(row.get("symbols", 0)) > 0:
            reasons.append(f"{_number(row['uncovered_symbols'])}/{_number(row['symbols'])} uncovered")
        if int(row.get("gate_errors", 0)):
            reasons.append(f"{_number(row['gate_errors'])} errors")
        for rule, count in row.get("top_rules", [])[:2]:
            reasons.append(f"{rule} x{int(count)}")
        reason_html = "".join(f'<span class="chip">{_text(reason)}</span>' for reason in reasons)
        table_rows.append([
            f'<span class="path">{_text(row["file"])}</span>',
            reason_html or "-",
            f'<code>{_text(row.get("command", "wingbox impact " + str(row["file"])))}</code>',
        ])
    return _table(
        [("File", "file"), ("Why review this first", ""), ("Next command", "cmd")],
        table_rows,
    ) + (
        '<p class="meta">Ranked by <code>commits * (1 + modules reached in 2 hops) * (1 + uncovered symbol share) '
        "+ gate_errors * 100 + gate_warnings * 2</code>.</p>"
    )


def _gate_section(gate: Mapping[str, Any]) -> str:
    if not gate:
        return '<p class="note">The gate did not run; see the notes at the end of the page.</p>'
    titles = gate.get("rule_titles", {}) if isinstance(gate.get("rule_titles"), Mapping) else {}
    max_count = max((int(f.get("findings", 0)) for f in gate.get("families", [])), default=0)
    rows = []
    for family in gate.get("families", []):
        if not family.get("ran"):
            rows.append([f"<code>{_text(family['family'])}</code>", _pill("not run", "muted"), "", "", "", "", ""])
            continue
        rule_parts = []
        for rule, count in family.get("top_rules", []):
            title = str(titles.get(rule, "")).strip()
            label = f"{rule} x{_number(count)}"
            if title:
                rule_parts.append(f"<div><b>{_text(label)}</b> <span class=\"meta\">- {_text(title)}</span></div>")
            else:
                rule_parts.append(f"<div>{_text(label)}</div>")
        total = int(family.get("findings", 0))
        tone = "bad" if family["error"] else ("warn" if family["warning"] else ("muted" if total else "ok"))
        result_label = "errors" if family["error"] else ("warnings" if family["warning"] else ("info" if total else "clean"))
        rows.append([
            f"<code>{_text(family['family'])}</code>",
            _pill(result_label, tone),
            _bar(_pct(total, max_count), tone if tone in ("bad", "warn") else "ok") if total else "",
            _number(family["error"]), _number(family["warning"]), _number(family["info"]),
            "".join(rule_parts) or "-",
        ])
    perf = gate.get("perf", {})
    perf_total = sum(int(count) for count in perf.values())
    perf_rules = ", ".join(f"{_text(rule)} x{_number(count)}" for rule, count in perf.items() if count)
    rows.append([
        "<code>PERF</code> <span class=\"meta\">(in quality)</span>",
        _pill("warnings" if perf_total else "clean", "warn" if perf_total else "ok"),
        _bar(_pct(perf_total, max_count), "warn") if perf_total else "",
        "0", _number(perf_total), "0", perf_rules or "No forced layout or unbatched Canvas 2D issues",
    ])
    table = _table(
        [("Family", ""), ("Result", ""), ("Volume", "bar-cell"), ("Errors", "n"), ("Warnings", "n"), ("Info", "n"), ("Most frequent rules", "")],
        rows,
    )
    notes = "".join(f'<p class="note">types: {_text(note)}</p>' for note in gate.get("types_notes", []))
    top_findings = gate.get("top_findings", [])
    details = ""
    if top_findings:
        finding_rows = []
        for item in top_findings:
            sev = str(item.get("severity", "warning"))
            tone = "bad" if sev == "error" else ("warn" if sev == "warning" else "muted")
            loc = f"{item['file']}:{item['line']}" if int(item.get("line", 0) or 0) > 0 else str(item["file"])
            title = f'<span class="rule-desc">{_text(item["title"])}</span>' if item.get("title") else ""
            finding_rows.append([
                _pill(sev, tone),
                f'<code>{_text(item["rule_id"])}</code>{title}',
                f'<span class="path">{_text(loc)}</span>',
                _text(item.get("message", "")),
            ])
        details = (
            "<h3>Sample actionable findings</h3>"
            '<p class="sub">Ordered by severity and family priority (security, arch, surfaces, infra, test-integrity, types, risk), capped at two examples per rule.</p>'
            + _table([("Severity", ""), ("Rule", ""), ("Location", "file"), ("Message", "")], finding_rows)
        )
    return table + notes + details + f'<p class="meta">{_number(gate.get("checked_files", 0))} files checked in {round(float(gate.get("elapsed_ms", 0.0)))} ms; all raw findings are in <a href="gate.json">gate.json</a>.</p>'


def _blast_section(rows: list[Mapping[str, Any]]) -> str:
    if not rows:
        return '<p class="note">The graph holds no module that other modules depend on.</p>'
    max_hops = max(int(row["within_two_hops"]) for row in rows)
    has_layers = any(str(row.get("layer", "other")) != "other" for row in rows)
    headers = [("File", "file")]
    if has_layers:
        headers.append(("Layer", ""))
    headers += [("Direct", "n"), ("Within 2 hops", "bar-cell"), ("Test files reached", "n")]
    table_rows = []
    for row in rows:
        hops = int(row["within_two_hops"])
        item = [f'<span class="path">{_text(row["file"])}</span>']
        if has_layers:
            item.append(_text(row["layer"]))
        item += [
            _number(row["direct"]),
            f'{_bar(_pct(hops, max_hops))}<b>{_number(hops)}</b>',
            _number(row["dependent_tests"]),
        ]
        table_rows.append(item)
    note = "" if has_layers else '<p class="meta">No layer rules are configured (<code>.wingbox/config.yaml</code>); layer column omitted.</p>'
    return _table(headers, table_rows) + note


def _hot_spot_section(hot_spots: Mapping[str, Any]) -> str:
    items = hot_spots.get("items", [])
    if not items:
        return '<p class="note">No history was available, or the recent commits touch no source file of the graph.</p>'
    rows = []
    for item in items:
        symbols, missing = int(item["symbols"]), int(item["uncovered_symbols"])
        ratio = float(item.get("uncovered_ratio", missing / symbols if symbols else 0.0))
        tone = "bad" if ratio >= 0.5 else ("warn" if missing else "ok")
        pct_label = f"{round(100 * ratio)}%" if symbols else "n/a"
        names = ", ".join(_text(name) for name in item.get("uncovered_names", []))
        rows.append([
            f'<span class="path">{_text(item["file"])}</span>',
            _number(item["changes"]),
            f'{_bar(100.0 * ratio, tone)}<span class="{tone}">{_number(missing)}/{_number(symbols)} ({pct_label})</span>',
            names or "-",
        ])
    table = _table(
        [("File", "file"), ("Commits", "n"), ("Uncovered symbols", "bar-cell"), ("Sample uncovered symbols", "")],
        rows,
    )
    return table + (
        f'<p class="meta">The {_number(hot_spots.get("commits_scanned", 0))} most recent commits without merges. '
        "Coverage is static: a symbol counts as covered when a test file reaches it through the code graph; "
        "public names are listed first in the sample.</p>"
    )


def _ci_section(ci: Mapping[str, Any]) -> str:
    if not ci or not ci.get("commits_sampled") or ci.get("mean_selected_share") is None or ci.get("mean_saved_share") is None:
        return '<p class="note">No estimate: the project has no history, no test files, or no recent commit touches a source file.</p>'
    run_pct = 100.0 * float(ci["mean_selected_share"])
    saved_pct = 100.0 * float(ci["mean_saved_share"])
    summary_bar = (
        f'<div class="bar-lg" title="Average affected tests run vs skipped"><i class="run" style="width:{run_pct:.1f}%"></i></div>'
        f'<div class="legend"><span><i style="background:var(--accent)"></i>Run: {_share(ci["mean_selected_share"])} '
        f'({_number(round(ci["mean_selected_tests"]))} of {_number(ci["total_tests"])} test files)</span>'
        f'<span><i style="background:var(--ok)"></i>Skipped: {_share(ci["mean_saved_share"])}</span></div>'
    )
    lines = [
        f'<p>Across the last {_number(ci["commits_sampled"])} commits touching source files, affected-test selection '
        f'runs <b>{_number(round(ci["mean_selected_tests"]))}</b> of <b>{_number(ci["total_tests"])}</b> test files on average '
        f'({_share(ci["mean_selected_share"])}), skipping <b>{_share(ci["mean_saved_share"])}</b> ({saved_pct:.0f}%).</p>',
        summary_bar,
    ]
    if ci.get("saved_minutes_per_run") is not None:
        lines.append(
            f'<p>For a {_text(ci["ci_minutes_full_suite"])}-minute full suite, that saves about '
            f'<b>{_text(ci["saved_minutes_per_run"])} minutes</b> per run.</p>'
        )
    rows = []
    for row in ci["rows"]:
        share = float(row["selected_share"])
        tone = "ok" if share <= 0.25 else ("warn" if share <= 0.6 else "bad")
        rows.append([
            f'<code>{_text(row["commit"])}</code>',
            _text(row["subject"]),
            _number(row["changed_files"]),
            f'{_bar(100.0 * share, tone)}{_number(row["selected_tests"])} ({_share(share)})',
        ])
    table = _table([("Commit", ""), ("Subject", ""), ("Files", "n"), ("Tests selected", "bar-cell")], rows)
    return "".join(lines) + table + f'<p class="meta">{_text(ci["assumption"])}</p>'


def _next_commands(summary: Mapping[str, Any]) -> str:
    blast = summary.get("blast_radius", [])
    spots = summary.get("hot_spots", {}).get("items", [])
    top_blast = blast[0]["file"] if blast else "path/to/file"
    top_spot = spots[0]["file"] if spots else top_blast
    lines = [
        "# Inspect blast radius of the highest-impact file",
        f"wingbox impact {top_blast}",
        "# Check exact uncovered symbols in the busiest hot spot",
        f"wingbox coverage gaps {top_spot} --human",
        "# Run only tests affected by your current changes",
        "wingbox affected-tests --diff --human",
        "# Enforce architecture and security gates in CI",
        "wingbox gate --diff origin/main --checks arch,security,surfaces --strict --format human",
    ]
    return '<pre class="cmds">' + _text("\n".join(lines)) + "</pre>"


def _summary_sentences(summary: Mapping[str, Any]) -> str:
    graph, gate, ci = summary["graph"], summary.get("gate", {}), summary.get("ci_savings", {})
    items = [
        f'Parsed <b>{_number(graph.get("modules", 0))}</b> modules ({_number(graph.get("test_modules", 0))} test files, '
        f'{_number(graph.get("entities", 0))} entities) in {_text(", ".join(name for name, _ in graph.get("languages", [])[:4]) or "no supported language")}.'
    ]
    if gate:
        errors = sum(int(f["error"]) for f in gate["families"])
        items.append(
            f'Gate ran across <b>{_number(len(gate["checks_run"]))}</b> families: '
            f'<b>{_number(errors)}</b> errors, <b>{_number(gate["total_findings"])}</b> total findings.'
        )
    priority = summary.get("priority_queue", [])
    if priority:
        n_commits = int(priority[0]["commits"])
        items.append(
            f'First file to inspect: <code>{_text(priority[0]["file"])}</code> '
            f'({_number(n_commits)} {"commit" if n_commits == 1 else "commits"}, {_number(priority[0]["within_two_hops"])} modules reached).'
        )
    elif summary.get("blast_radius"):
        first = summary["blast_radius"][0]
        items.append(f'Widest blast radius: <code>{_text(first["file"])}</code> ({_number(first["within_two_hops"])} modules reached in 2 hops).')
    if ci and ci.get("commits_sampled"):
        extra = f' (~{_text(ci["saved_minutes_per_run"])} min saved per run)' if ci.get("saved_minutes_per_run") is not None else ""
        items.append(f'Affected-test selection skips <b>{_share(ci["mean_saved_share"])}</b> of test files on a typical commit{extra}.')
    return '<ul class="tldr">' + "".join(f"<li>{item}</li>" for item in items) + "</ul>"


def render_index(summary: Mapping[str, Any]) -> str:
    """The text of index.html for the summary written to audit-summary.json."""
    gate, ci, graph = summary.get("gate", {}), summary.get("ci_savings", {}), summary["graph"]
    errors = sum(int(f["error"]) for f in gate.get("families", []))
    blast = summary.get("blast_radius", [])
    ci_detail = f'~{_text(ci["saved_minutes_per_run"])} min saved per run' if ci.get("saved_minutes_per_run") is not None else ""
    cards = "".join([
        _card(_number(graph.get("modules", 0)), "modules in code graph", "", f'{_number(graph.get("test_modules", 0))} test files'),
        _card(_number(gate.get("total_findings", 0)), "gate findings", "bad" if errors else ("warn" if gate.get("total_findings") else "ok"), f'{_number(errors)} errors across {len(gate.get("checks_run", []))} families'),
        _card(_number(blast[0]["within_two_hops"]) if blast else "0", "widest 2-hop blast radius", "warn" if blast and int(blast[0]["within_two_hops"]) >= 20 else "", f'<code>{_text(blast[0]["file"])}</code>' if blast else ""),
        _card(_share(ci.get("mean_saved_share")) if ci else "n/a", "test files skipped per commit", "ok" if ci.get("mean_saved_share") else "", ci_detail),
    ])
    errors_list = "".join(f"<li>{_text(item)}</li>" for item in summary.get("errors", []))
    notes = f"<h2>Audit notes</h2><ul>{errors_list}</ul>" if errors_list else ""
    revision = f" at <code>{_text(summary['revision'])}</code>" if summary.get("revision") else ""
    priority_section = ""
    if summary.get("priority_queue"):
        priority_section = (
            "<h2>Start here: highest-risk files</h2>"
            '<p class="sub">Files combining high change frequency, wide blast radius, uncovered symbols, and gate findings.</p>'
            + _priority_section(summary["priority_queue"])
        )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Wingbox Audit - {_text(summary["project"])}</title>
<style>{_STYLE}</style>
</head>
<body>
<main>
<header>
<p class="eyebrow">Wingbox Air-Gapped Audit</p>
<h1>{_text(summary["project"])}</h1>
<p class="meta">Revision{revision} &middot; Wingbox {_text(summary["wingbox_version"])} &middot; {_text(summary["generated"])}</p>
<div class="badges">
<span class="badge">Read-only source mount</span>
<span class="badge">Zero network access</span>
<span class="badge">No external assets or scripts</span>
<span class="badge">Schema {_text(summary["schema"])}</span>
</div>
</header>
<div class="cards">{cards}</div>
{_summary_sentences(summary)}
{priority_section}
<h2>Quality gate by family</h2>
<p class="sub">Static graph checks across all rule families; native <code>types</code> runs when a checker is installed on PATH.</p>
{_gate_section(gate)}
<h2>Top 10 blast radius</h2>
<p class="sub">Production modules whose changes reach the most other modules within two hops.</p>
{_blast_section(blast)}
<h2>Hot spots and coverage gaps</h2>
<p class="sub">Most frequently changed production files in recent git history, paired with static symbol coverage gaps.</p>
{_hot_spot_section(summary.get("hot_spots", {}))}
<h2>Estimated CI saving</h2>
{_ci_section(ci)}
<h2>Architecture map</h2>
<iframe src="map.html?theme=auto&amp;embed=1" title="Wingbox architecture map" loading="lazy"></iframe>
<p class="meta"><a href="map.html">Open the interactive map in a full window</a></p>
<h2>Run deeper checks locally</h2>
{_next_commands(summary)}
<h2>How this report was made</h2>
<p>The audit copied the tracked sources into a temporary folder outside the repository and left the mounted folder untouched.
No network connection was used; this page and the map contain no external resource. Results reflect the static code graph,
so runtime dispatch, reflection, and generated code can introduce dependencies the graph does not list.</p>
<p class="files">Artifacts: <a href="index.html">index.html</a>, <a href="map.html">map.html</a>, <a href="gate.json">gate.json</a>,
<a href="audit-summary.json">audit-summary.json</a>.</p>
{notes}
</main>
</body>
</html>
"""
