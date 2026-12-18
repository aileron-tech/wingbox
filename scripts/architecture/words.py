"""Matching a folder name to the words of a style: exact name, spelling variant.

Two steps, cheapest first; the first that matches decides and is recorded:

1. exact     the normalised name is a word of the dictionary (lowercase, "-" and
             "_" dropped, a dotted name read by its last word: index.toml).
2. spelling  trigram-indexed Jaro-Winkler + n-gram Dice match to a dictionary
             word when both have at least SPELLING_MIN_LENGTH letters and differ
             in length by at most 1 (controlers, conrtollers, repositorys).

The results of both steps on the test half of benchmarks/architecture/labels.tsv
are in benchmarks/architecture/README.md.
"""
from __future__ import annotations

import functools
from dataclasses import dataclass, field
from typing import Iterable, Literal, Mapping, Optional

try:
    from ..fuzzy_bm25 import FuzzyIndex
except ImportError:  # loaded as a top-level script module
    from fuzzy_bm25 import FuzzyIndex

SPELLING_MIN_LENGTH = 7
SPELLING_MIN_SCORE = 0.83
SPELLING_MIN_JARO_WINKLER = 0.935
SPELLING_LONG_MIN_JARO_WINKLER = 0.96
SPELLING_MIN_DICE = 0.45

MatchStep = Literal["exact", "spelling"]


@dataclass(frozen=True)
class WordMatch:
    role: str          # the role (layer, group) the name maps to
    step: MatchStep    # which step produced the match
    via: str           # the dictionary word it matched
    similarity: float  # 1.0 for exact, blended Jaro-Winkler + trigram Dice for spelling


def normalise(segment: str) -> str:
    """index.toml [matching]: lowercase, drop - and _, read a dotted name by its last word."""
    lowered = segment.lower()
    word = lowered if lowered.startswith(".") else lowered.split(".")[-1]
    return word.replace("-", "").replace("_", "")


def levenshtein(a: str, b: str) -> int:
    """Levenshtein edit distance between two strings (kept for legacy callers/tests)."""
    if len(a) < len(b):
        return levenshtein(b, a)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a):
        curr = [i + 1]
        for j, cb in enumerate(b):
            curr.append(min(prev[j + 1] + 1, curr[j] + 1, prev[j] + (ca != cb)))
        prev = curr
    return prev[-1]


# ---------------------------------------------------------------------------
# Dictionaries
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Dictionary:
    """Words -> role, for one style (or one group set)."""

    words: Mapping[str, str]                       # normalised word -> role
    fuzzy_index: Optional[FuzzyIndex] = field(default=None, repr=False, compare=False)


def make_dictionary(entries: Iterable[tuple[str, str]]) -> Dictionary:
    """Dictionary from (word, role) pairs; the first role given for a word wins."""
    words: dict[str, str] = {}
    for word, role in entries:
        key = normalise(word)
        if key and key not in words:
            words[key] = role
    return Dictionary(words=words, fuzzy_index=FuzzyIndex(words.items()))


@functools.lru_cache(maxsize=256)
def _dictionary_index(dictionary: Dictionary) -> FuzzyIndex:
    """Return the trigram/Jaro-Winkler index of a dictionary, building it once if needed."""
    if dictionary.fuzzy_index is not None:
        return dictionary.fuzzy_index
    return FuzzyIndex(dictionary.words.items())


@dataclass(frozen=True)
class MatchSettings:
    spelling: bool = True
    spelling_min_length: int = SPELLING_MIN_LENGTH


DEFAULT_SETTINGS = MatchSettings()


def match_name(segment: str, dictionary: Dictionary, settings: MatchSettings = DEFAULT_SETTINGS) -> Optional[WordMatch]:
    """The role of a folder name in a dictionary, or None."""
    return _match_cached(segment, dictionary, settings)


@functools.lru_cache(maxsize=262144)
def _match_cached(segment: str, dictionary: Dictionary, settings: MatchSettings) -> Optional[WordMatch]:
    key = normalise(segment)
    if not key:
        return None
    role = dictionary.words.get(key)
    if role is not None:
        return WordMatch(role=role, step="exact", via=key, similarity=1.0)
    if settings.spelling and len(key) >= settings.spelling_min_length:
        index = _dictionary_index(dictionary)
        min_jw = SPELLING_LONG_MIN_JARO_WINKLER if len(key) >= 10 else SPELLING_MIN_JARO_WINKLER
        hits = index.search(
            key,
            top_k=1,
            min_score=SPELLING_MIN_SCORE,
            min_jaro_winkler=min_jw,
            min_dice=SPELLING_MIN_DICE,
            min_length=settings.spelling_min_length,
            max_length_diff=1,
            include_subsequence=False,
        )
        if hits:
            best = hits[0]
            return WordMatch(
                role=best.payload if isinstance(best.payload, str) else dictionary.words[best.term],
                step="spelling",
                via=best.term,
                similarity=best.score,
            )
    return None


# Hashing a Dictionary for the cache: identity is enough, dictionaries are built once per style.
Dictionary.__hash__ = object.__hash__  # type: ignore[assignment]
Dictionary.__eq__ = object.__eq__      # type: ignore[assignment]
