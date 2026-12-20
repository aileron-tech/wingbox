"""Offline git-history risk gates: Temporal Coupling (`RISK004`) and Churn Hotspots (`RISK005`).

All git invocations route strictly through `scripts/git_safe.py` (no hooks, no fsmonitor,
no remote fetch, capped to recent non-merge commits, short timeout). Gracefully returns
no findings on non-git directories or shallow histories (< 3 commits).
"""
from __future__ import annotations

import os
import statistics
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

try:
    from . import git_safe
except ImportError:  # pragma: no cover
    import git_safe  # type: ignore

DEFAULT_HISTORY_COMMITS = 200
MAX_FILES_PER_COMMIT = 25
MIN_HISTORY_COMMITS = 3
COCHANGE_MIN_COUNT = 3
COCHANGE_MIN_RATIO = 0.60
COCHANGE_MAX_COMPANIONS_PER_FILE = 2
HOTSPOT_MIN_COMMITS = 10
HOTSPOT_MEDIAN_MULTIPLIER = 3.0
HOTSPOT_MIN_BLAST_RADIUS = 5

_NOISE_BASENAMES = frozenset({
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
    "cargo.lock",
    "poetry.lock",
    "uv.lock",
    "pipfile.lock",
    "composer.lock",
    "gemfile.lock",
    "go.sum",
    "changelog.md",
    "log.md",
})

_NOISE_SUFFIXES = (".snap", ".min.js", ".min.css", ".map")


def _is_noise_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").strip("/")
    if not norm:
        return True
    if norm.startswith(".wingbox/") or "/.wingbox/" in norm:
        return True
    lower = norm.lower()
    base = lower.rsplit("/", 1)[-1]
    if base in _NOISE_BASENAMES:
        return True
    if lower.endswith(_NOISE_SUFFIXES):
        return True
    return False


@dataclass(frozen=True)
class GitHistoryStats:
    """Aggregated offline commit stats over recent non-merge history."""

    commits_scanned: int
    file_commits: Mapping[str, int]
    co_changes: Mapping[str, Mapping[str, int]]
    median_commits: float


def parse_git_log_commits(
    raw_stdout: str,
    max_files_per_commit: int = MAX_FILES_PER_COMMIT,
) -> list[frozenset[str]]:
    """Parse `git log --name-only --pretty=format:---WINGBOX-COMMIT---` output into file sets."""
    commits: list[frozenset[str]] = []
    current: set[str] = set()
    in_commit = False

    for raw_line in raw_stdout.splitlines():
        line = raw_line.strip()
        if line == "---WINGBOX-COMMIT---":
            if in_commit and current and len(current) <= max_files_per_commit:
                commits.append(frozenset(current))
            current = set()
            in_commit = True
            continue
        if not line or not in_commit:
            continue
        norm = line.replace("\\", "/").lstrip("./")
        if not _is_noise_path(norm):
            current.add(norm)

    if in_commit and current and len(current) <= max_files_per_commit:
        commits.append(frozenset(current))
    return commits


def build_git_history_stats(commits: Sequence[frozenset[str]]) -> GitHistoryStats:
    """Pure aggregation of per-file commit counts and pairwise co-change counts."""
    file_counts: dict[str, int] = {}
    pair_counts: dict[str, dict[str, int]] = {}

    for files in commits:
        ordered = sorted(files)
        for f in ordered:
            file_counts[f] = file_counts.get(f, 0) + 1
        if len(ordered) >= 2:
            for i, a in enumerate(ordered):
                a_map = pair_counts.setdefault(a, {})
                for b in ordered[i + 1 :]:
                    b_map = pair_counts.setdefault(b, {})
                    a_map[b] = a_map.get(b, 0) + 1
                    b_map[a] = b_map.get(a, 0) + 1

    median = float(statistics.median(file_counts.values())) if file_counts else 0.0
    return GitHistoryStats(
        commits_scanned=len(commits),
        file_commits=file_counts,
        co_changes=pair_counts,
        median_commits=median,
    )


def collect_git_history_stats(
    abs_root: str,
    max_commits: int = DEFAULT_HISTORY_COMMITS,
    max_files_per_commit: int = MAX_FILES_PER_COMMIT,
    timeout_sec: float = 5.0,
) -> GitHistoryStats:
    """Safely mine recent non-merge commit history from local `.git` (offline, <150ms typical)."""
    empty = GitHistoryStats(0, {}, {}, 0.0)
    try:
        proc = git_safe.run(
            abs_root,
            "log",
            [
                "-n",
                str(max_commits),
                "--no-merges",
                "--no-renames",
                "--name-only",
                "--pretty=format:---WINGBOX-COMMIT---",
            ],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
    except (OSError, Exception):
        return empty
    if not proc.stdout:
        return empty
    commits = parse_git_log_commits(proc.stdout, max_files_per_commit=max_files_per_commit)
    if len(commits) < MIN_HISTORY_COMMITS:
        return empty
    return build_git_history_stats(commits)


def evaluate_git_risk_rules(
    abs_root: str,
    changed_prod_files: Sequence[str],
    all_changed_files: set[str],
    blast_radius_by_file: Mapping[str, int],
    make_fingerprint: Callable[[str, str, str, str, str], str],
    finding_cls: Any,
    history_stats: GitHistoryStats | None = None,
    cochange_min_count: int = COCHANGE_MIN_COUNT,
    cochange_min_ratio: float = COCHANGE_MIN_RATIO,
    hotspot_min_commits: int = HOTSPOT_MIN_COMMITS,
    hotspot_min_blast_radius: int = HOTSPOT_MIN_BLAST_RADIUS,
) -> list[Any]:
    """Evaluate `RISK004` (temporal co-change coupling) and `RISK005` (churn hotspot escalation)."""
    if not changed_prod_files:
        return []

    stats = history_stats if history_stats is not None else collect_git_history_stats(abs_root)
    if stats.commits_scanned < MIN_HISTORY_COMMITS:
        return []

    findings: list[Any] = []
    norm_all_changed = {p.replace("\\", "/").lstrip("./") for p in all_changed_files}

    # 5d. RISK004: Missing historically co-changed companion file (temporal coupling)
    for pf in sorted(changed_prod_files):
        norm_pf = pf.replace("\\", "/").lstrip("./")
        total_c = stats.file_commits.get(norm_pf, 0)
        if total_c < cochange_min_count:
            continue
        peers = stats.co_changes.get(norm_pf, {})
        if not peers:
            continue

        candidates: list[tuple[int, float, str]] = []
        for other, count in peers.items():
            if other == norm_pf or other in norm_all_changed:
                continue
            if count < cochange_min_count:
                continue
            ratio = count / total_c
            if ratio < cochange_min_ratio:
                continue
            if not os.path.isfile(os.path.join(abs_root, other)):
                continue
            candidates.append((count, ratio, other))

        candidates.sort(key=lambda item: (-item[0], -item[1], item[2]))
        for count, ratio, companion in candidates[:COCHANGE_MAX_COMPANIONS_PER_FILE]:
            pct = int(round(ratio * 100))
            fp = make_fingerprint("RISK004", "risk", pf, companion, f"cochange:{count}/{total_c}")
            findings.append(
                finding_cls(
                    rule_id="RISK004",
                    family="risk",
                    severity="warning",
                    file=pf,
                    line=1,
                    end_line=1,
                    symbol=companion,
                    message=(
                        f"'{pf}' changed in {count}/{total_c} ({pct}%) of recent commits alongside "
                        f"'{companion}', which was not updated in this diff"
                    ),
                    hint=(
                        f"Inspect '{companion}' to verify whether it requires a matching update "
                        f"(contract, schema, config, or companion test)."
                    ),
                    fingerprint=fp,
                    metadata={
                        "companion": companion,
                        "co_changes": count,
                        "file_commits": total_c,
                        "coupling_ratio": round(ratio, 3),
                        "window_commits": stats.commits_scanned,
                    },
                )
            )

    # 5e. RISK005: High-churn + high-blast-radius hotspot escalation
    churn_threshold = max(
        hotspot_min_commits,
        int(round(stats.median_commits * HOTSPOT_MEDIAN_MULTIPLIER)),
    )
    for pf in sorted(changed_prod_files):
        norm_pf = pf.replace("\\", "/").lstrip("./")
        commits_c = stats.file_commits.get(norm_pf, 0)
        blast = int(blast_radius_by_file.get(pf, blast_radius_by_file.get(norm_pf, 0)))
        if commits_c >= churn_threshold and blast >= hotspot_min_blast_radius:
            fp = make_fingerprint("RISK005", "risk", pf, "", f"hotspot:{commits_c}:{blast}")
            findings.append(
                finding_cls(
                    rule_id="RISK005",
                    family="risk",
                    severity="warning",
                    file=pf,
                    line=1,
                    end_line=1,
                    symbol="",
                    message=(
                        f"Churn hotspot '{pf}' touched in {commits_c} of the last "
                        f"{stats.commits_scanned} commits (repo median {stats.median_commits:.1f}) "
                        f"with blast radius {blast}"
                    ),
                    hint=(
                        f"Extra review recommended for hotspot '{pf}': consider isolating changes "
                        f"behind a narrower module boundary and verifying all {blast} dependents."
                    ),
                    fingerprint=fp,
                    metadata={
                        "commits": commits_c,
                        "median_commits": round(stats.median_commits, 2),
                        "churn_threshold": churn_threshold,
                        "blast_radius": blast,
                        "window_commits": stats.commits_scanned,
                    },
                )
            )

    return findings
