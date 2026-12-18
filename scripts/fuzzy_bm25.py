"""Fast, zero-dependency fuzzy matching (n-gram / Jaro-Winkler / subsequence) + BM25 engine.

Provides:
- Identifier-aware tokenization (camelCase, PascalCase, XMLHttp, snake_case, kebab-case, paths, dots).
- Character n-gram (trigram/bigram) extraction and Dice/Jaccard similarities.
- Jaro and Jaro-Winkler similarity (prefix-boosted, transposition-friendly).
- Ordered subsequence and acronym scoring (e.g., ``vbp`` -> ``VoiceBroadcastPlayback``).
- ``FuzzyIndex``: inverted character trigram/bigram + length-bucketed candidate pruning with
  Jaro-Winkler / Dice / subsequence reranking (sub-millisecond lookups, avoiding O(N*M) scans).
- ``BM25Index``: Okapi BM25 (k1=1.5, b=0.75) with Lucene-safe non-negative IDF weighting.
- ``FuzzyBM25Index``: hybrid code/module search combining BM25 IDF ranking, trigram-pruned
  Jaro-Winkler typo recovery, and O(1)-indexed acronym/subsequence matching.
"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence, Set as AbstractSet
from dataclasses import dataclass
from typing import Any, Optional

_TOKEN_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_COMPACT_RE = re.compile(r"[^a-zA-Z0-9]+")


# ---------------------------------------------------------------------------
# Tokenization & identifier helpers
# ---------------------------------------------------------------------------


def tokenize_identifier(text: str) -> tuple[str, ...]:
    """Split an identifier, file path, or query into lowercase semantic tokens.

    Handles camelCase, PascalCase, acronyms (XMLHttpRequest -> xml, http, request),
    snake_case, kebab-case, dot-separated names, colons, and path separators.
    """
    if not text:
        return ()
    return tuple(match.lower() for match in _TOKEN_RE.findall(text))


def identifier_initials(text: str) -> str:
    """Return the concatenated leading letters of identifier tokens (e.g. VoiceBroadcastPlayback -> vbp)."""
    tokens = tokenize_identifier(text)
    if not tokens:
        return ""
    return "".join(tok[0] for tok in tokens if tok)


def _basename(path: str) -> str:
    """Return the final path/module segment without trailing separators."""
    trimmed = path.rstrip("/\\")
    if not trimmed:
        return path
    slash = max(trimmed.rfind("/"), trimmed.rfind("\\"))
    return trimmed[slash + 1:] if slash >= 0 else trimmed


# ---------------------------------------------------------------------------
# Character n-grams and set similarities
# ---------------------------------------------------------------------------


def char_ngrams(text: str, n: int = 3, pad: bool = True) -> frozenset[str]:
    """Extract unique character n-grams from ``text`` (lowercased).

    When ``pad`` is True, boundary sentinels ``^`` and ``$`` are added so prefix
    and suffix characters participate in multiple n-grams. Short strings fall back
    to the full padded string so they remain indexable.
    """
    if not text or n <= 0:
        return frozenset()
    norm = text.lower()
    padded = f"^{norm}$" if pad else norm
    if len(padded) <= n:
        return frozenset((padded,))
    return frozenset(padded[i:i + n] for i in range(len(padded) - n + 1))


def char_bigrams(text: str, pad: bool = True) -> frozenset[str]:
    """Extract unique character bigrams from ``text``."""
    return char_ngrams(text, n=2, pad=pad)


def char_trigrams(text: str, pad: bool = True) -> frozenset[str]:
    """Extract unique character trigrams from ``text``."""
    return char_ngrams(text, n=3, pad=pad)


def ngram_dice(a: str, b: str, n: int = 3, pad: bool = True) -> float:
    """Sorensen-Dice similarity over character n-grams in [0.0, 1.0]."""
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    if a.lower() == b.lower():
        return 1.0
    ga = char_ngrams(a, n=n, pad=pad)
    gb = char_ngrams(b, n=n, pad=pad)
    total = len(ga) + len(gb)
    if total == 0:
        return 0.0
    return (2.0 * len(ga & gb)) / total


def ngram_jaccard(a: str, b: str, n: int = 3, pad: bool = True) -> float:
    """Jaccard similarity over character n-grams in [0.0, 1.0]."""
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    if a.lower() == b.lower():
        return 1.0
    ga = char_ngrams(a, n=n, pad=pad)
    gb = char_ngrams(b, n=n, pad=pad)
    union = len(ga | gb)
    if union == 0:
        return 0.0
    return len(ga & gb) / union


# ---------------------------------------------------------------------------
# Jaro & Jaro-Winkler similarity
# ---------------------------------------------------------------------------


def jaro_similarity(a: str, b: str) -> float:
    """Compute the Jaro string similarity in [0.0, 1.0].

    Handles character transpositions naturally (e.g., ``conrtoller`` vs ``controller``).
    """
    if a == b:
        return 1.0
    len_a = len(a)
    len_b = len(b)
    if len_a == 0 or len_b == 0:
        return 0.0

    match_dist = max(len_a, len_b) // 2 - 1
    if match_dist < 0:
        match_dist = 0

    a_matches = [False] * len_a
    b_matches = [False] * len_b
    matches = 0

    for i in range(len_a):
        start = i - match_dist
        if start < 0:
            start = 0
        end = i + match_dist + 1
        if end > len_b:
            end = len_b
        ca = a[i]
        for j in range(start, end):
            if not b_matches[j] and ca == b[j]:
                a_matches[i] = True
                b_matches[j] = True
                matches += 1
                break

    if matches == 0:
        return 0.0

    transpositions = 0
    k = 0
    for i in range(len_a):
        if a_matches[i]:
            while not b_matches[k]:
                k += 1
            if a[i] != b[k]:
                transpositions += 1
            k += 1

    m = float(matches)
    return (m / len_a + m / len_b + (m - transpositions * 0.5) / m) / 3.0


def jaro_winkler(
    a: str,
    b: str,
    *,
    prefix_scale: float = 0.1,
    max_prefix: int = 4,
) -> float:
    """Compute the Jaro-Winkler similarity in [0.0, 1.0].

    Rewards common prefixes up to ``max_prefix`` characters, making it well suited
    for identifiers, paths, and architectural role names.
    """
    jaro = jaro_similarity(a, b)
    if jaro <= 0.0 or jaro >= 1.0:
        return jaro
    limit = min(len(a), len(b), max_prefix)
    prefix = 0
    while prefix < limit and a[prefix] == b[prefix]:
        prefix += 1
    if prefix == 0:
        return jaro
    score = jaro + prefix * prefix_scale * (1.0 - jaro)
    return 1.0 if score > 1.0 else score


# ---------------------------------------------------------------------------
# Ordered subsequence & acronym scoring
# ---------------------------------------------------------------------------


def _boundary_positions(target: str) -> tuple[int, ...]:
    """Return character indices in ``target`` that start a word/identifier segment."""
    positions: list[int] = []
    length = len(target)
    for i, ch in enumerate(target):
        if not ch.isalnum():
            continue
        if i == 0:
            positions.append(0)
            continue
        prev = target[i - 1]
        if not prev.isalnum():
            positions.append(i)
        elif ch.isupper() and prev.islower():
            positions.append(i)
        elif ch.isupper() and prev.isupper() and i + 1 < length and target[i + 1].islower():
            positions.append(i)
        elif ch.isdigit() != prev.isdigit():
            positions.append(i)
    return tuple(positions)


def _is_subsequence_from(q: str, q_start: int, t: str, t_start: int) -> bool:
    """Check whether ``q[q_start:]`` is an ordered subsequence of ``t[t_start:]``."""
    pos = t_start - 1
    for i in range(q_start, len(q)):
        pos = t.find(q[i], pos + 1)
        if pos == -1:
            return False
    return True


def subsequence_score(query: str, target: str) -> float:
    """Score how well ``query`` matches ``target`` as an ordered subsequence or acronym.

    Returns a float in [0.0, 1.0]:
    - 1.0 for exact case-insensitive match.
    - ~0.85-0.95 for exact/prefix acronyms (e.g., ``vbp`` -> ``VoiceBroadcastPlayback``).
    - ~0.55-0.88 for boundary-aligned or compact subsequences (e.g., ``usrctrl`` -> ``UserController``).
    - Low score (<0.30) for sparse scattered matches, 0.0 when not a subsequence.
    """
    if not query or not target:
        return 0.0
    q = query.lower()
    t = target.lower()
    if len(q) > len(t):
        return 0.0
    if q == t:
        return 1.0

    # Fast C-level rejection when query is not an ordered subsequence of target.
    pos = -1
    for ch in q:
        pos = t.find(ch, pos + 1)
        if pos == -1:
            return 0.0

    # Check exact or prefix acronym match on full target and on basename segment.
    acronym_score = 0.0
    for segment, weight in ((target, 1.0), (_basename(target), 0.97)):
        if not segment:
            continue
        bounds = _boundary_positions(segment)
        if not bounds:
            continue
        seg_lower = segment.lower()
        initials = "".join(seg_lower[idx] for idx in bounds)
        if len(q) >= 2 and q == initials:
            acronym_score = max(acronym_score, 0.93 * weight)
        elif len(q) >= 2 and initials.startswith(q):
            ratio = len(q) / len(initials)
            acronym_score = max(acronym_score, (0.78 + 0.12 * ratio) * weight)
        elif len(q) >= 3 and _is_subsequence_from(q, 0, initials, 0):
            ratio = len(q) / len(initials)
            acronym_score = max(acronym_score, (0.68 + 0.14 * ratio) * weight)

    # Boundary-preferring greedy alignment on the target string.
    boundaries = _boundary_positions(target)
    boundary_set = frozenset(boundaries)
    matched_positions: list[int] = []
    prev_pos = -1
    q_len = len(q)

    for idx, ch in enumerate(q):
        # 1. Prefer immediate continuation after previous matched character.
        cand = prev_pos + 1
        if prev_pos >= 0 and cand < len(t) and t[cand] == ch and _is_subsequence_from(q, idx + 1, t, cand + 1):
            matched_positions.append(cand)
            prev_pos = cand
            continue

        # 2. Prefer a word-boundary match that still allows the rest of query to match.
        chosen = -1
        for bpos in boundaries:
            if bpos <= prev_pos:
                continue
            if t[bpos] == ch and _is_subsequence_from(q, idx + 1, t, bpos + 1):
                chosen = bpos
                break

        # 3. Otherwise take the earliest valid occurrence.
        if chosen == -1:
            chosen = t.find(ch, prev_pos + 1)
            if chosen == -1:
                return acronym_score
        matched_positions.append(chosen)
        prev_pos = chosen

    # Evaluate alignment quality: boundaries, consecutive runs, span compactness, coverage.
    boundary_or_run = 0
    consecutive = 0
    matched_boundaries = 0
    for idx, mpos in enumerate(matched_positions):
        is_bound = mpos in boundary_set
        if is_bound:
            matched_boundaries += 1
        is_consec = idx > 0 and mpos == matched_positions[idx - 1] + 1
        if is_consec:
            consecutive += 1
        if is_bound or (is_consec and (idx == 1 and matched_positions[0] in boundary_set or boundary_or_run > 0)):
            boundary_or_run += 1

    boundary_ratio = boundary_or_run / q_len
    consecutive_ratio = consecutive / (q_len - 1) if q_len > 1 else (1.0 if matched_positions[0] in boundary_set else 0.0)
    span = matched_positions[-1] - matched_positions[0] + 1
    compactness = q_len / span
    coverage = q_len / len(t)

    align_score = (
        0.42 * boundary_ratio
        + 0.22 * consecutive_ratio
        + 0.22 * compactness
        + 0.14 * coverage
    )
    if matched_boundaries >= 2 and boundaries:
        align_score += 0.10 * (matched_boundaries / len(boundaries))
    if matched_positions[0] == 0:
        align_score += 0.05
    elif matched_positions[0] in boundary_set:
        align_score += 0.03
    align_score = min(0.95, align_score)

    return max(acronym_score, align_score)


def fuzzy_similarity(a: str, b: str, *, include_subsequence: bool = False) -> float:
    """Combined fuzzy similarity in [0.0, 1.0] blending Jaro-Winkler and trigram Dice."""
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    la = a.lower()
    lb = b.lower()
    if la == lb:
        return 1.0
    jw = jaro_winkler(la, lb)
    dice = ngram_dice(la, lb, n=3, pad=True)
    score = 0.72 * jw + 0.28 * dice
    if include_subsequence:
        sub = subsequence_score(a, b)
        if sub > score:
            score = sub
    return score


# ---------------------------------------------------------------------------
# Fast Fuzzy Index (trigram/bigram inverted index + length bucketing)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FuzzyMatch:
    """A ranked candidate returned by ``FuzzyIndex.search``."""

    term: str
    score: float
    jaro_winkler: float
    ngram_dice: float
    subsequence: float = 0.0
    exact: bool = False
    payload: Any = None


class FuzzyIndex:
    """Trigram/bigram inverted index for fast fuzzy candidate pruning and Jaro-Winkler ranking.

    Instead of scanning all N terms with O(N*M) edit distance, queries probe inverted
    n-gram posting lists in O(query_ngrams * avg_postings) and only evaluate Jaro-Winkler
    on candidates sharing n-grams or acronym initials.
    """

    __slots__ = (
        "_terms",
        "_lower",
        "_lengths",
        "_payloads",
        "_exact",
        "_trigrams",
        "_trigram_counts",
        "_bigrams",
        "_bigram_counts",
        "_acronyms",
    )

    def __init__(self, entries: Iterable[str | tuple[str, Any]] = ()) -> None:
        terms: list[str] = []
        lower: list[str] = []
        lengths: list[int] = []
        payloads: list[Any] = []
        exact: dict[str, int] = {}
        trigrams: dict[str, list[int]] = defaultdict(list)
        trigram_counts: list[int] = []
        bigrams: dict[str, list[int]] = defaultdict(list)
        bigram_counts: list[int] = []
        acronyms: dict[str, list[int]] = defaultdict(list)

        for item in entries:
            if isinstance(item, tuple):
                term, payload = item[0], item[1]
            else:
                term, payload = item, None
            if not term:
                continue
            low = term.lower()
            idx = len(terms)
            terms.append(term)
            lower.append(low)
            lengths.append(len(low))
            payloads.append(payload)
            if low not in exact:
                exact[low] = idx

            tgrams = char_trigrams(low, pad=True)
            trigram_counts.append(len(tgrams))
            for g in tgrams:
                trigrams[g].append(idx)

            bgrams = char_bigrams(low, pad=True)
            bigram_counts.append(len(bgrams))
            for g in bgrams:
                bigrams[g].append(idx)

            init = identifier_initials(term)
            if len(init) >= 2:
                acronyms[init].append(idx)
                if len(init) >= 3:
                    acronyms[init[:2]].append(idx)

        self._terms = tuple(terms)
        self._lower = tuple(lower)
        self._lengths = tuple(lengths)
        self._payloads = tuple(payloads)
        self._exact = exact
        self._trigrams = {k: tuple(v) for k, v in trigrams.items()}
        self._trigram_counts = tuple(trigram_counts)
        self._bigrams = {k: tuple(v) for k, v in bigrams.items()}
        self._bigram_counts = tuple(bigram_counts)
        self._acronyms = {k: tuple(v) for k, v in acronyms.items()}

    def __len__(self) -> int:
        return len(self._terms)

    def search(
        self,
        query: str,
        *,
        top_k: int = 10,
        min_score: float = 0.72,
        min_jaro_winkler: float = 0.0,
        min_dice: float = 0.0,
        min_length: int = 0,
        max_length_diff: Optional[int] = None,
        include_subsequence: bool = True,
        candidate_cap: int = 128,
    ) -> list[FuzzyMatch]:
        """Return up to ``top_k`` best fuzzy matches for ``query``."""
        if not query or not self._terms or top_k <= 0:
            return []

        q_lower = query.lower()
        q_len = len(q_lower)

        # Fast exact check.
        results: list[FuzzyMatch] = []
        seen_exact = self._exact.get(q_lower)
        if seen_exact is not None and self._lengths[seen_exact] >= min_length:
            results.append(
                FuzzyMatch(
                    term=self._terms[seen_exact],
                    score=1.0,
                    jaro_winkler=1.0,
                    ngram_dice=1.0,
                    subsequence=1.0,
                    exact=True,
                    payload=self._payloads[seen_exact],
                )
            )
            if top_k == 1:
                return results

        # Choose trigram index (or bigram index for very short queries < 4 chars).
        use_bigrams = q_len < 4
        if use_bigrams:
            q_grams = char_bigrams(q_lower, pad=True)
            postings_map = self._bigrams
            gram_counts = self._bigram_counts
        else:
            q_grams = char_trigrams(q_lower, pad=True)
            postings_map = self._trigrams
            gram_counts = self._trigram_counts

        q_gram_count = len(q_grams)
        overlaps: dict[int, int] = {}
        lengths = self._lengths

        for gram in q_grams:
            posting = postings_map.get(gram)
            if posting is None:
                continue
            for idx in posting:
                cand_len = lengths[idx]
                if cand_len < min_length:
                    continue
                if max_length_diff is not None and abs(cand_len - q_len) > max_length_diff:
                    continue
                overlaps[idx] = overlaps.get(idx, 0) + 1

        # Rank trigram/bigram candidates by fast Dice upper score and cap expensive JW work.
        scored_cands: list[tuple[float, int]] = []
        for idx, shared in overlaps.items():
            if idx == seen_exact:
                continue
            denom = q_gram_count + gram_counts[idx]
            dice = (2.0 * shared) / denom if denom else 0.0
            if dice >= min_dice:
                scored_cands.append((dice, idx))

        if len(scored_cands) > candidate_cap:
            scored_cands.sort(key=lambda pair: (-pair[0], pair[1]))
            scored_cands = scored_cands[:candidate_cap]

        cand_dice: dict[int, float] = {idx: dice for dice, idx in scored_cands}

        # Union O(1) acronym candidates when subsequence matching is enabled.
        if include_subsequence and max_length_diff is None and 2 <= q_len <= 10:
            q_compact = _COMPACT_RE.sub("", q_lower)
            if q_compact:
                acronym_hits = self._acronyms.get(q_compact, ())
                if not acronym_hits and len(q_compact) >= 2:
                    acronym_hits = self._acronyms.get(q_compact[:2], ())
                for idx in acronym_hits:
                    if idx == seen_exact or lengths[idx] < min_length:
                        continue
                    if idx not in cand_dice:
                        cand_dice[idx] = 0.0

        lower_terms = self._lower
        orig_terms = self._terms
        payloads = self._payloads

        for idx, dice in cand_dice.items():
            cand_low = lower_terms[idx]
            jw = jaro_winkler(q_lower, cand_low)
            sub = subsequence_score(query, orig_terms[idx]) if include_subsequence else 0.0

            # When trigram index was bypassed via acronym lookup, compute trigram Dice only if needed.
            if use_bigrams and dice > 0.0:
                trigram_dice = ngram_dice(q_lower, cand_low, n=3, pad=True)
            else:
                trigram_dice = dice

            blended = 0.72 * jw + 0.28 * trigram_dice
            if include_subsequence and sub > blended and jw >= min_jaro_winkler:
                final_score = sub
            else:
                final_score = blended

            if jw < min_jaro_winkler and (not include_subsequence or sub < min_score):
                continue
            if final_score >= min_score:
                results.append(
                    FuzzyMatch(
                        term=orig_terms[idx],
                        score=final_score,
                        jaro_winkler=jw,
                        ngram_dice=trigram_dice,
                        subsequence=sub,
                        exact=False,
                        payload=payloads[idx],
                    )
                )

        results.sort(key=lambda m: (-1 if m.exact else 0, -round(m.score, 9), -round(m.jaro_winkler, 9), m.term))
        return results[:top_k]


# ---------------------------------------------------------------------------
# Okapi BM25 Index
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SearchResult:
    """A ranked document returned by ``BM25Index`` or ``FuzzyBM25Index``."""

    doc_id: str
    score: float
    bm25_score: float = 0.0
    fuzzy_score: float = 0.0
    matched_terms: tuple[str, ...] = ()


class BM25Index:
    """Okapi BM25 inverted index (k1=1.5, b=0.75) with identifier-aware tokenization.

    Uses Lucene-style non-negative IDF:
        IDF(t) = ln((N - df(t) + 0.5) / (df(t) + 0.5) + 1.0)
    so rare domain terms strictly outweigh ubiquitous terms (index, utils, service).
    """

    __slots__ = (
        "k1",
        "b",
        "_doc_ids",
        "_doc_id_to_idx",
        "_doc_lengths",
        "_postings",
        "_avgdl",
        "_idf_cache",
        "_dirty",
    )

    def __init__(self, *, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self._doc_ids: list[str] = []
        self._doc_id_to_idx: dict[str, int] = {}
        self._doc_lengths: list[int] = []
        self._postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self._avgdl: float = 0.0
        self._idf_cache: dict[str, float] = {}
        self._dirty: bool = False

    def __len__(self) -> int:
        return len(self._doc_ids)

    @property
    def vocabulary(self) -> tuple[str, ...]:
        """All indexed lowercase terms."""
        return tuple(self._postings.keys())

    def add_document(self, doc_id: str, text: str) -> None:
        """Tokenize ``text`` and add a document to the BM25 index."""
        self.add_tokens(doc_id, tokenize_identifier(text))

    def add_tokens(self, doc_id: str, tokens: Sequence[str]) -> None:
        """Add pre-tokenized terms for ``doc_id``."""
        idx = len(self._doc_ids)
        self._doc_ids.append(doc_id)
        self._doc_id_to_idx[doc_id] = idx
        self._doc_lengths.append(len(tokens))
        if tokens:
            counts = Counter(tokens)
            postings = self._postings
            for term, tf in counts.items():
                postings[term].append((idx, tf))
        self._dirty = True

    def add_weighted_fields(self, doc_id: str, fields: Sequence[tuple[str, int]]) -> None:
        """Add a document with integer-weighted text fields (e.g. basename x3, symbols x2, path x1)."""
        counts: Counter[str] = Counter()
        total_len = 0
        for text, weight in fields:
            if not text or weight <= 0:
                continue
            toks = tokenize_identifier(text)
            if not toks:
                continue
            total_len += len(toks) * weight
            for tok in toks:
                counts[tok] += weight
        idx = len(self._doc_ids)
        self._doc_ids.append(doc_id)
        self._doc_id_to_idx[doc_id] = idx
        self._doc_lengths.append(total_len)
        postings = self._postings
        for term, tf in counts.items():
            postings[term].append((idx, tf))
        self._dirty = True

    def _finalize(self) -> None:
        if not self._dirty:
            return
        n = len(self._doc_ids)
        self._avgdl = (sum(self._doc_lengths) / n) if n else 0.0
        self._idf_cache.clear()
        self._dirty = False

    def idf(self, term: str) -> float:
        """Compute Lucene-safe BM25 IDF for a lowercase term."""
        self._finalize()
        cached = self._idf_cache.get(term)
        if cached is not None:
            return cached
        n = len(self._doc_ids)
        if n == 0:
            return 0.0
        posting = self._postings.get(term)
        df = len(posting) if posting is not None else 0
        val = math.log((n - df + 0.5) / (df + 0.5) + 1.0)
        self._idf_cache[term] = val
        return val

    def score_term_postings(
        self,
        term: str,
        *,
        weight: float = 1.0,
        allowed_indices: Optional[AbstractSet[int]] = None,
    ) -> list[tuple[int, float]]:
        """Score all documents containing ``term`` and return ``(doc_idx, score)`` pairs."""
        self._finalize()
        posting = self._postings.get(term)
        if not posting:
            return []
        idf_val = self.idf(term) * weight
        if idf_val <= 0.0:
            return []
        k1 = self.k1
        b = self.b
        avgdl = self._avgdl or 1.0
        k1_plus_1 = k1 + 1.0
        one_minus_b = 1.0 - b
        b_over_avgdl = b / avgdl
        lengths = self._doc_lengths

        out: list[tuple[int, float]] = []
        if allowed_indices is None:
            for doc_idx, tf in posting:
                denom = tf + k1 * (one_minus_b + b_over_avgdl * lengths[doc_idx])
                out.append((doc_idx, idf_val * (tf * k1_plus_1) / denom))
        else:
            for doc_idx, tf in posting:
                if doc_idx not in allowed_indices:
                    continue
                denom = tf + k1 * (one_minus_b + b_over_avgdl * lengths[doc_idx])
                out.append((doc_idx, idf_val * (tf * k1_plus_1) / denom))
        return out

    def search(
        self,
        query: str,
        *,
        top_k: int = 10,
        min_score: float = 0.0,
        candidate_ids: Optional[AbstractSet[str]] = None,
    ) -> list[SearchResult]:
        """Rank documents matching ``query`` using Okapi BM25."""
        self._finalize()
        if not query or not self._doc_ids or top_k <= 0:
            return []
        q_tokens = tokenize_identifier(query)
        if not q_tokens:
            return []

        allowed: Optional[set[int]] = None
        if candidate_ids is not None:
            allowed = {
                self._doc_id_to_idx[cid]
                for cid in candidate_ids
                if cid in self._doc_id_to_idx
            }
            if not allowed:
                return []

        scores: dict[int, float] = {}
        matched: dict[int, list[str]] = defaultdict(list)
        q_counts = Counter(q_tokens)

        for term, q_tf in q_counts.items():
            for doc_idx, term_score in self.score_term_postings(term, weight=float(q_tf), allowed_indices=allowed):
                scores[doc_idx] = scores.get(doc_idx, 0.0) + term_score
                matched[doc_idx].append(term)

        doc_ids = self._doc_ids
        ranked = [
            SearchResult(
                doc_id=doc_ids[idx],
                score=score,
                bm25_score=score,
                fuzzy_score=0.0,
                matched_terms=tuple(sorted(matched[idx])),
            )
            for idx, score in scores.items()
            if score > min_score
        ]
        ranked.sort(key=lambda r: (-round(r.score, 9), r.doc_id))
        return ranked[:top_k]


# ---------------------------------------------------------------------------
# Hybrid Fuzzy + BM25 Search Index
# ---------------------------------------------------------------------------


class FuzzyBM25Index:
    """Hybrid code & module search combining Okapi BM25 with trigram/Jaro-Winkler/acronym fuzzy matching.

    Retrieval stages:
    1. Exact tokenized BM25 over weighted fields (basename, symbols, path, purpose).
    2. Trigram-pruned Jaro-Winkler vocabulary expansion for misspelled/transposed query tokens.
    3. O(1) acronym/initials index lookup + ordered subsequence scoring (e.g., ``vbp`` -> ``VoiceBroadcastPlayback``).
    4. Exact/basename Jaro-Winkler boost on retrieved candidates for crisp tie-breaking.
    """

    __slots__ = (
        "_bm25",
        "_doc_ids",
        "_doc_id_to_idx",
        "_basenames",
        "_symbols",
        "_acronyms",
        "_vocab_fuzzy",
        "_dirty",
    )

    def __init__(self, *, k1: float = 1.5, b: float = 0.75) -> None:
        self._bm25 = BM25Index(k1=k1, b=b)
        self._doc_ids: list[str] = []
        self._doc_id_to_idx: dict[str, int] = {}
        self._basenames: list[str] = []
        self._symbols: list[tuple[str, ...]] = []
        self._acronyms: dict[str, list[int]] = defaultdict(list)
        self._vocab_fuzzy: Optional[FuzzyIndex] = None
        self._dirty: bool = False

    def __len__(self) -> int:
        return len(self._doc_ids)

    @property
    def bm25(self) -> BM25Index:
        """Underlying BM25 index (useful for IDF inspection)."""
        return self._bm25

    def add_document(
        self,
        doc_id: str,
        *,
        path: str = "",
        symbols: Sequence[str] = (),
        purpose: str = "",
        extra_text: str = "",
    ) -> None:
        """Index one module/file/code item with field-weighted BM25 and acronym entries."""
        idx = len(self._doc_ids)
        self._doc_ids.append(doc_id)
        self._doc_id_to_idx[doc_id] = idx

        effective_path = path or doc_id
        base = _basename(effective_path)
        self._basenames.append(base)
        sym_tuple = tuple(s for s in symbols if s)
        self._symbols.append(sym_tuple)

        fields: list[tuple[str, int]] = [
            (base, 3),
            (effective_path, 1),
        ]
        if sym_tuple:
            fields.append((" ".join(sym_tuple), 2))
        if purpose and purpose != "general module":
            fields.append((purpose, 1))
        if extra_text:
            fields.append((extra_text, 1))
        self._bm25.add_weighted_fields(doc_id, fields)

        # Index acronym initials of basename and every symbol for O(1) acronym queries.
        seen_inits: set[str] = set()
        for ident in (base, *sym_tuple):
            init = identifier_initials(ident)
            if len(init) >= 2:
                seen_inits.add(init)
                if len(init) >= 3:
                    seen_inits.add(init[:2])
        for init in seen_inits:
            self._acronyms[init].append(idx)

        self._dirty = True

    def _ensure_ready(self) -> None:
        if not self._dirty:
            return
        self._bm25._finalize()
        self._vocab_fuzzy = FuzzyIndex(self._bm25.vocabulary)
        self._dirty = False

    def search(
        self,
        query: str,
        *,
        top_k: int = 10,
        min_score: float = 0.0,
        fuzzy_min_similarity: float = 0.80,
        candidate_ids: Optional[AbstractSet[str]] = None,
    ) -> list[SearchResult]:
        """Search indexed documents with BM25 + Jaro-Winkler/trigram + acronym/subsequence scoring."""
        self._ensure_ready()
        if not query or not query.strip() or not self._doc_ids or top_k <= 0:
            return []

        allowed: Optional[set[int]] = None
        if candidate_ids is not None:
            allowed = {
                self._doc_id_to_idx[cid]
                for cid in candidate_ids
                if cid in self._doc_id_to_idx
            }
            if not allowed:
                return []

        q_stripped = query.strip()
        q_lower = q_stripped.lower()
        q_tokens = tokenize_identifier(q_stripped)
        q_counts = Counter(q_tokens)

        bm25_scores: dict[int, float] = {}
        fuzzy_scores: dict[int, float] = {}
        matched_terms: dict[int, set[str]] = defaultdict(set)

        # 1. Exact BM25 pass over tokenized query terms.
        exact_hit_tokens: set[str] = set()
        for term, q_tf in q_counts.items():
            hits = self._bm25.score_term_postings(term, weight=float(q_tf), allowed_indices=allowed)
            if hits:
                exact_hit_tokens.add(term)
                for doc_idx, term_score in hits:
                    bm25_scores[doc_idx] = bm25_scores.get(doc_idx, 0.0) + term_score
                    matched_terms[doc_idx].add(term)

        # 2. Fast trigram-pruned Jaro-Winkler vocabulary expansion for typos & transpositions.
        vocab_fuzzy = self._vocab_fuzzy
        if vocab_fuzzy is not None:
            for term, q_tf in q_counts.items():
                # Skip very short tokens to prevent noisy short-word false positives.
                if len(term) < 4:
                    continue
                # Expand tokens with no exact match, or long tokens where close spelling variants exist.
                max_len_diff = 1 if len(term) < 7 else 2
                fuzzy_hits = vocab_fuzzy.search(
                    term,
                    top_k=5,
                    min_score=fuzzy_min_similarity,
                    min_jaro_winkler=0.84,
                    min_dice=0.35,
                    min_length=4,
                    max_length_diff=max_len_diff,
                    include_subsequence=False,
                )
                for fm in fuzzy_hits:
                    if fm.exact or fm.term == term:
                        continue
                    # Discount fuzzy expansion relative to exact BM25 matches.
                    discount = (fm.score ** 2) * (0.80 if term not in exact_hit_tokens else 0.35)
                    for doc_idx, term_score in self._bm25.score_term_postings(
                        fm.term, weight=float(q_tf) * discount, allowed_indices=allowed
                    ):
                        bm25_scores[doc_idx] = bm25_scores.get(doc_idx, 0.0) + term_score
                        if fm.score > fuzzy_scores.get(doc_idx, 0.0):
                            fuzzy_scores[doc_idx] = fm.score
                        matched_terms[doc_idx].add(fm.term)

        # 3. O(1) acronym & subsequence matching (e.g., "vbp" -> VoiceBroadcastPlayback).
        q_compact = _COMPACT_RE.sub("", q_lower)
        acronym_candidates: set[int] = set()
        if 2 <= len(q_compact) <= 12 and len(q_tokens) <= 2:
            exact_acros = self._acronyms.get(q_compact, ())
            for idx in exact_acros:
                if allowed is None or idx in allowed:
                    acronym_candidates.add(idx)
            if not acronym_candidates and len(q_compact) >= 2:
                prefix_acros = self._acronyms.get(q_compact[:2], ())
                for idx in prefix_acros:
                    if allowed is None or idx in allowed:
                        acronym_candidates.add(idx)

        # Also score all allowed candidates directly when caller passes a small candidate subset.
        if allowed is not None and len(allowed) <= 200:
            acronym_candidates.update(allowed)

        # Compute calibrated scale for acronym/fuzzy boosts relative to corpus IDF.
        n_docs = len(self._doc_ids)
        ref_idf = math.log((n_docs + 0.5) / 1.5 + 1.0) if n_docs > 0 else 1.0

        basenames = self._basenames
        symbols = self._symbols
        doc_ids = self._doc_ids

        # Collect all candidates that received a BM25, fuzzy, or acronym signal.
        all_candidates = set(bm25_scores.keys()) | acronym_candidates

        results: list[SearchResult] = []
        for idx in all_candidates:
            b_score = bm25_scores.get(idx, 0.0)
            f_score = fuzzy_scores.get(idx, 0.0)

            base = basenames[idx]
            base_low = base.lower()
            doc_id = doc_ids[idx]
            doc_low = doc_id.lower()

            # Check exact doc_id / basename match and Jaro-Winkler / subsequence affinity.
            exact_boost = 0.0
            if q_lower == doc_low or q_lower == base_low:
                exact_boost = ref_idf * 2.5
                f_score = 1.0
            else:
                # Best subsequence / acronym match across basename and exported symbols.
                best_sub = 0.0
                if len(q_compact) >= 2:
                    sub_base = subsequence_score(q_stripped, base)
                    if sub_base > best_sub:
                        best_sub = sub_base
                    for sym in symbols[idx]:
                        if q_lower == sym.lower():
                            exact_boost = max(exact_boost, ref_idf * 2.2)
                            best_sub = 1.0
                            break
                        sub_sym = subsequence_score(q_stripped, sym)
                        if sub_sym > best_sub:
                            best_sub = sub_sym

                # Only award standalone subsequence credit when strong (>= 0.72, e.g. acronym or tight boundary match).
                if best_sub >= 0.72:
                    f_score = max(f_score, best_sub)
                    exact_boost = max(exact_boost, ref_idf * 1.4 * best_sub)
                elif b_score > 0.0:
                    # Mild basename Jaro-Winkler tie-breaker for BM25 hits.
                    jw_base = jaro_winkler(q_lower, base_low)
                    if jw_base >= 0.75:
                        f_score = max(f_score, jw_base)
                        exact_boost = max(exact_boost, ref_idf * 0.35 * jw_base)
                elif allowed is not None:
                    # Small candidate rerank mode: allow direct Jaro-Winkler on basename.
                    jw_base = jaro_winkler(q_lower, base_low)
                    if jw_base >= fuzzy_min_similarity:
                        f_score = max(f_score, jw_base)
                        exact_boost = max(exact_boost, ref_idf * 0.9 * jw_base)

            total = b_score + exact_boost
            if total > min_score:
                results.append(
                    SearchResult(
                        doc_id=doc_id,
                        score=total,
                        bm25_score=b_score,
                        fuzzy_score=f_score,
                        matched_terms=tuple(sorted(matched_terms.get(idx, ()))),
                    )
                )

        results.sort(key=lambda r: (-round(r.score, 9), -round(r.bm25_score, 9), r.doc_id))
        return results[:top_k]
