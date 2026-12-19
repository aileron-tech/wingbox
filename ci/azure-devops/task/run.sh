#!/usr/bin/env bash
set -euo pipefail

# Wingbox Quality Gate runner for Azure Pipelines (cloud and air-gapped self-hosted agents).
# Reads Azure Pipelines task inputs from INPUT_* environment variables.

ROOT="${INPUT_ROOT:-${BUILD_SOURCESDIRECTORY:-.}}"
CHECKS="${INPUT_CHECKS:-all}"
DIFF_REF="${INPUT_DIFFREF:-}"
COVERAGE_REPORTS="${INPUT_COVERAGEREPORTS:-}"
DEPTH="${INPUT_DEPTH:-2}"
INCLUDE_SURFACES="${INPUT_INCLUDESURFACES:-true}"
MIN_DIFF_COV="${INPUT_MINDIFFCOVERAGE:-}"
MIN_IMPACT_COV="${INPUT_MINIMPACTCOVERAGE:-}"
MAX_BLAST_RADIUS="${INPUT_MAXBLASTRADIUS:-20}"
STRICT="${INPUT_STRICT:-false}"
FAIL_ON="${INPUT_FAILON:-}"
BLOCK_RULES="${INPUT_BLOCKRULES:-}"
FORMAT="${INPUT_FORMAT:-azure}"
SARIF_FILE="${INPUT_SARIFFILE:-}"
WINGBOX_BIN="${INPUT_WINGBOXEXECUTABLE:-wingbox}"
OFFLINE_MODE="${INPUT_OFFLINEMODE:-true}"

if ! command -v "${WINGBOX_BIN}" >/dev/null 2>&1; then
  if [ "${OFFLINE_MODE}" = "true" ]; then
    echo "##vso[task.logissue type=error;code=WINGBOX_MISSING]Wingbox executable '${WINGBOX_BIN}' not found in offline mode. Pre-install wingbox on the self-hosted agent."
    exit 3
  fi
  python3 -m pip install --quiet --upgrade wingbox
  WINGBOX_BIN="wingbox"
fi

echo "[wingbox] Indexing repository at ${ROOT}"
"${WINGBOX_BIN}" build "${ROOT}"

if [ -z "${DIFF_REF}" ]; then
  if [ -n "${SYSTEM_PULLREQUEST_TARGETBRANCH:-}" ]; then
    TARGET_BRANCH="${SYSTEM_PULLREQUEST_TARGETBRANCH#refs/heads/}"
    if git -C "${ROOT}" rev-parse --verify "origin/${TARGET_BRANCH}" >/dev/null 2>&1; then
      DIFF_REF="origin/${TARGET_BRANCH}"
    elif git -C "${ROOT}" rev-parse --verify "${TARGET_BRANCH}" >/dev/null 2>&1; then
      DIFF_REF="${TARGET_BRANCH}"
    fi
  fi
  if [ -z "${DIFF_REF}" ]; then
    if git -C "${ROOT}" rev-parse --verify HEAD~1 >/dev/null 2>&1; then
      DIFF_REF="HEAD~1"
    else
      DIFF_REF="HEAD"
    fi
  fi
fi

ARGS=(
  --root "${ROOT}"
  --diff "${DIFF_REF}"
  --checks "${CHECKS}"
  --depth "${DEPTH}"
  --max-blast-radius "${MAX_BLAST_RADIUS}"
  --no-refresh
)

if [ "${INCLUDE_SURFACES}" = "true" ]; then
  ARGS+=(--include-surfaces)
else
  ARGS+=(--no-surfaces)
fi

if [ -n "${MIN_DIFF_COV}" ]; then
  ARGS+=(--min-diff-coverage "${MIN_DIFF_COV}")
fi

if [ -n "${MIN_IMPACT_COV}" ]; then
  ARGS+=(--min-impact-coverage "${MIN_IMPACT_COV}")
fi

if [ -n "${COVERAGE_REPORTS}" ]; then
  while IFS= read -r report_path; do
    report_path="$(echo "${report_path}" | xargs)"
    if [ -n "${report_path}" ]; then
      ARGS+=(--from "${report_path}")
    fi
  done <<< "${COVERAGE_REPORTS}"
fi

if [ "${STRICT}" = "true" ]; then
  ARGS+=(--strict)
fi

if [ -n "${FAIL_ON}" ]; then
  ARGS+=(--fail-on "${FAIL_ON}")
fi

if [ -n "${BLOCK_RULES}" ]; then
  ARGS+=(--block-rules "${BLOCK_RULES}")
fi

ARTIFACT_DIR="${BUILD_ARTIFACTSTAGINGDIRECTORY:-${ROOT}/.wingbox}"
mkdir -p "${ARTIFACT_DIR}"
JSON_REPORT="${ARTIFACT_DIR}/wingbox-gate.json"
MD_REPORT="${ARTIFACT_DIR}/wingbox-gate.md"

set +e
"${WINGBOX_BIN}" gate "${ARGS[@]}" --format "${FORMAT}"
GATE_EXIT=$?
set -e

"${WINGBOX_BIN}" gate "${ARGS[@]}" --format json --out "${JSON_REPORT}" || true
"${WINGBOX_BIN}" gate "${ARGS[@]}" --format markdown --out "${MD_REPORT}" || true

if [ -n "${SARIF_FILE}" ]; then
  mkdir -p "$(dirname "${SARIF_FILE}")"
  "${WINGBOX_BIN}" gate "${ARGS[@]}" --format sarif --out "${SARIF_FILE}" || true
fi

if [ -f "${MD_REPORT}" ]; then
  echo "##vso[task.uploadsummary]${MD_REPORT}"
fi

if [ "${GATE_EXIT}" -ne 0 ]; then
  echo "##vso[task.logissue type=error;code=WINGBOX_GATE]Wingbox quality gate failed (exit code ${GATE_EXIT})."
  exit "${GATE_EXIT}"
fi
