"""Unit, ranking, integration, and performance tests for scripts/fuzzy_bm25.py
and its integrations in architecture/words.py, lang/purpose.py, and code_graph_search.py."""
from __future__ import annotations

import io
import tempfile
import textwrap
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from scripts import code_graph_search
from scripts.architecture import words
from scripts.architecture.detect import layer_dictionary
from scripts.architecture.library import load_library
from scripts.fuzzy_bm25 import (
    BM25Index,
    FuzzyBM25Index,
    FuzzyIndex,
    char_bigrams,
    char_trigrams,
    fuzzy_similarity,
    identifier_initials,
    jaro_similarity,
    jaro_winkler,
    ngram_dice,
    ngram_jaccard,
    subsequence_score,
    tokenize_identifier,
)
from scripts.lang import purpose


class TokenizerAndNgramTest(unittest.TestCase):
    def test_identifier_tokenizer_splits_all_naming_styles(self) -> None:
        self.assertEqual(("camel", "case", "name"), tokenize_identifier("camelCaseName"))
        self.assertEqual(("pascal", "case", "name"), tokenize_identifier("PascalCaseName"))
        self.assertEqual(("xml", "http", "request"), tokenize_identifier("XMLHttpRequest"))
        self.assertEqual(("snake", "case", "name"), tokenize_identifier("snake_case_name"))
        self.assertEqual(("kebab", "case", "name"), tokenize_identifier("kebab-case-name"))
        self.assertEqual(
            ("src", "audio", "voice", "broadcast", "playback", "ts"),
            tokenize_identifier("src/audio/voice_broadcast.playback.ts"),
        )
        self.assertEqual(("v", "2", "api"), tokenize_identifier("v2Api"))

    def test_identifier_initials(self) -> None:
        self.assertEqual("vbp", identifier_initials("VoiceBroadcastPlayback"))
        self.assertEqual("vbr", identifier_initials("VoiceBroadcastRecording"))
        self.assertEqual("cgs", identifier_initials("code_graph_search"))

    def test_char_ngrams_and_set_similarities(self) -> None:
        self.assertIn("^co", char_trigrams("controller"))
        self.assertIn("er$", char_trigrams("controller"))
        self.assertIn("^a", char_bigrams("ab"))
        self.assertEqual(1.0, ngram_dice("controller", "controller"))
        self.assertEqual(1.0, ngram_jaccard("controller", "controller"))
        self.assertGreater(ngram_dice("controlers", "controllers"), 0.75)
        self.assertGreater(ngram_jaccard("controlers", "controllers"), 0.60)
        self.assertLess(ngram_dice("banana", "controller"), 0.15)


class JaroWinklerAndSubsequenceTest(unittest.TestCase):
    def test_jaro_winkler_handles_transpositions_and_prefix_boost(self) -> None:
        jw_trans = jaro_winkler("conrtoller", "controller")
        j_trans = jaro_similarity("conrtoller", "controller")
        self.assertGreater(jw_trans, j_trans)
        self.assertGreater(jw_trans, 0.97)
        self.assertGreater(jaro_winkler("controlers", "controllers"), 0.97)
        self.assertGreater(jaro_winkler("repositorys", "repository"), 0.97)
        self.assertLess(jaro_winkler("banana", "controller"), 0.55)

    def test_subsequence_and_acronym_scoring(self) -> None:
        self.assertEqual(1.0, subsequence_score("VoiceBroadcastPlayback", "VoiceBroadcastPlayback"))
        self.assertGreaterEqual(subsequence_score("vbp", "VoiceBroadcastPlayback"), 0.85)
        self.assertGreaterEqual(subsequence_score("vbr", "VoiceBroadcastRecording"), 0.85)
        self.assertEqual(0.0, subsequence_score("vbp", "VoiceBroadcastRecording"))
        self.assertGreaterEqual(subsequence_score("cgs", "code_graph_search"), 0.85)
        self.assertGreaterEqual(subsequence_score("usrctrl", "UserController"), 0.65)
        # Scattered accidental subsequence in a long unrelated identifier must stay low.
        self.assertLess(subsequence_score("abc", "a_very_long_unrelated_xbycz_name"), 0.35)

    def test_fuzzy_similarity_blend(self) -> None:
        self.assertEqual(1.0, fuzzy_similarity("Controller", "controller"))
        self.assertGreater(fuzzy_similarity("conrtoller", "controller"), 0.85)
        self.assertGreater(
            fuzzy_similarity("vbp", "VoiceBroadcastPlayback", include_subsequence=True),
            0.85,
        )


class BM25RankingTest(unittest.TestCase):
    def test_idf_ranks_rare_domain_terms_above_ubiquitous_terms(self) -> None:
        index = BM25Index(k1=1.5, b=0.75)
        for i in range(150):
            index.add_document(f"src/common/service_{i}/index.ts", f"src common service utils index helper_{i}")
        index.add_document(
            "src/billing/invoice_reconciliation_service.ts",
            "src billing invoice reconciliation service",
        )
        index.add_document(
            "src/audio/voice_broadcast_playback.ts",
            "src audio voice broadcast playback utils",
        )

        self.assertGreater(index.idf("reconciliation"), index.idf("service"))
        self.assertGreater(index.idf("broadcast"), index.idf("utils"))
        self.assertGreater(index.idf("playback"), index.idf("index"))

        hits = index.search("reconciliation service", top_k=5)
        self.assertTrue(hits)
        self.assertEqual("src/billing/invoice_reconciliation_service.ts", hits[0].doc_id)
        self.assertGreater(hits[0].score, hits[1].score * 2.0)

    def test_length_normalization_prefers_focused_match(self) -> None:
        index = BM25Index(k1=1.5, b=0.75)
        index.add_document("src/auth/token.ts", "auth token")
        index.add_document(
            "src/misc/kitchen_sink.ts",
            "auth token " + " ".join(f"noise_{i}" for i in range(40)),
        )
        hits = index.search("auth token", top_k=2)
        self.assertEqual("src/auth/token.ts", hits[0].doc_id)


class HybridFuzzyBM25Test(unittest.TestCase):
    def _build_corpus(self) -> FuzzyBM25Index:
        idx = FuzzyBM25Index()
        for i in range(80):
            idx.add_document(
                f"src/shared/utils_{i}/index",
                symbols=[f"UtilHelper{i}", f"BaseService{i}"],
                purpose="shared utilities",
            )
        idx.add_document(
            "src/audio/voice_broadcast_playback",
            symbols=["VoiceBroadcastPlayback", "startPlayback"],
            purpose="audio playback service",
        )
        idx.add_document(
            "src/audio/voice_broadcast_recording",
            symbols=["VoiceBroadcastRecording", "startRecording"],
            purpose="audio recording service",
        )
        idx.add_document(
            "src/api/user_controller",
            symbols=["UserController", "getUserProfile"],
            purpose="API controller",
        )
        idx.add_document(
            "src/billing/invoice_reconciliation",
            symbols=["InvoiceReconciliationService", "reconcileLedger"],
            purpose="billing reconciliation",
        )
        return idx

    def test_typo_and_transposition_recovery(self) -> None:
        idx = self._build_corpus()
        hits = idx.search("conrtoller", top_k=5)
        self.assertTrue(hits)
        self.assertEqual("src/api/user_controller", hits[0].doc_id)

        hits_rec = idx.search("reconciliaton", top_k=5)
        self.assertTrue(hits_rec)
        self.assertEqual("src/billing/invoice_reconciliation", hits_rec[0].doc_id)

    def test_acronym_retrieval(self) -> None:
        idx = self._build_corpus()
        hits_vbp = idx.search("vbp", top_k=5)
        self.assertTrue(hits_vbp)
        self.assertEqual("src/audio/voice_broadcast_playback", hits_vbp[0].doc_id)

        hits_vbr = idx.search("vbr", top_k=5)
        self.assertTrue(hits_vbr)
        self.assertEqual("src/audio/voice_broadcast_recording", hits_vbr[0].doc_id)

    def test_noise_queries_return_no_high_confidence_matches(self) -> None:
        idx = self._build_corpus()
        hits = idx.search("zzzqxyz", top_k=5)
        self.assertEqual([], hits)


class WordsAndPurposeIntegrationTest(unittest.TestCase):
    def test_words_trigram_jaro_winkler_matching_and_short_word_safety(self) -> None:
        lib = load_library()
        layered = layer_dictionary(lib.style("layered"))

        exact = words.match_name("controllers", layered)
        self.assertIsNotNone(exact)
        self.assertEqual(("api", "exact", 1.0), (exact.role, exact.step, exact.similarity))

        # Transposition + omission typos match via spelling step.
        for typo, expected_role in (
            ("controlers", "api"),
            ("conrtollers", "api"),
            ("repositorys", "infra"),
            ("servcies", "service"),
        ):
            match = words.match_name(typo, layered)
            self.assertIsNotNone(match, typo)
            self.assertEqual((expected_role, "spelling"), (match.role, match.step), typo)

        # Short words and unrelated real words must NOT false-positive.
        for non_match in ("s3", "stories", "servers", "banana", "giraffe", "sheets"):
            match = words.match_name(non_match, layered)
            if match is not None:
                self.assertNotEqual("spelling", match.step, non_match)

    def test_purpose_suffix_matching_without_false_positives(self) -> None:
        self.assertEqual(
            "API controller",
            purpose.infer_purpose("lib/part.py", "", "python", [{"name": "UserControllers", "kind": "class", "line": 1}]),
        )
        self.assertEqual(
            "service",
            purpose.infer_purpose("lib/part.py", "", "python", [{"name": "OrderServices", "kind": "class", "line": 1}]),
        )
        self.assertEqual(
            "repository",
            purpose.infer_purpose("lib/part.py", "", "python", [{"name": "ItemRepositoryy", "kind": "class", "line": 1}]),
        )
        for no_role in ("Storey", "EventHandlre", "UserControler"):
            self.assertEqual(
                "general module",
                purpose.infer_purpose("lib/part.py", "", "python", [{"name": no_role, "kind": "class", "line": 1}]),
            )


class CodeGraphSearchIntegrationTest(unittest.TestCase):
    def _load_graph(self) -> tuple[code_graph_search.CodeGraph, str]:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        sexp_path = Path(tmpdir.name) / ".wingbox" / "index.sexp"
        sexp_path.parent.mkdir(parents=True, exist_ok=True)
        sexp_path.write_text(
            textwrap.dedent(
                """
                (code-graph :schema 1 :files 4 :nodes 4 :edges 1 :violations 0)
                (paths
                  (src
                    (audio
                      (m1 voice_broadcast_playback)
                      (m2 voice_broadcast_recording)
                    )
                    (api
                      (m3 user_controller)
                    )
                    (shared
                      (m4 index)
                    )
                  )
                )
                (node m1 ts service)
                (node m2 ts service)
                (node m3 ts api)
                (node m4 ts shared)
                (cls m1 VoiceBroadcastPlayback 10)
                (cls m2 VoiceBroadcastRecording 10)
                (cls m3 UserController 5)
                (imports m3 m1)
                """
            ).strip()
            + "\n",
            encoding="utf-8",
        )
        graph = code_graph_search.CodeGraph()
        loaded = graph.load(str(sexp_path))
        self.assertIsInstance(loaded, code_graph_search.MapLoadOk)
        return graph, str(sexp_path)

    def test_search_and_quick_handle_typos_and_acronyms(self) -> None:
        graph, sexp_path = self._load_graph()

        # Typo transposition via search.
        out = io.StringIO()
        with redirect_stdout(out):
            code_graph_search.cmd_search(graph, "conrtoller", sexp_path)
        self.assertIn("(result src/api/user_controller)", out.getvalue())

        # Acronym via quick.
        out_quick = io.StringIO()
        with redirect_stdout(out_quick):
            code_graph_search.cmd_quick(graph, "vbp", sexp_path)
        self.assertIn("(analyze src/audio/voice_broadcast_playback", out_quick.getvalue())

        # Noise query returns zero matches.
        out_noise = io.StringIO()
        with redirect_stdout(out_noise):
            code_graph_search.cmd_search(graph, "zzzq", sexp_path)
        self.assertEqual("(result-count 0)", out_noise.getvalue().strip())


class PerformanceBenchmarkTest(unittest.TestCase):
    def test_10k_file_corpus_query_under_50ms_and_faster_than_levenshtein(self) -> None:
        n_files = 10_000
        domains = (
            "billing", "auth", "catalog", "shipping", "inventory",
            "analytics", "notifications", "payments", "reporting", "search",
        )
        roles = (
            "controller", "service", "repository", "handler", "gateway",
            "adapter", "validator", "mapper", "worker", "scheduler",
        )

        # Build a 10,000-file synthetic corpus.
        corpus = FuzzyBM25Index()
        vocab_terms: list[str] = []
        for i in range(n_files):
            dom = domains[i % len(domains)]
            role = roles[(i // len(domains)) % len(roles)]
            mod = f"packages/{dom}/src/{role}s/{dom}_{role}_{i}"
            sym = f"{dom.capitalize()}{role.capitalize()}{i}"
            corpus.add_document(mod, symbols=[sym], purpose=f"{dom} {role}")
            vocab_terms.append(f"{dom}_{role}_{i}")
        corpus.add_document(
            "packages/audio/src/playback/voice_broadcast_playback",
            symbols=["VoiceBroadcastPlayback"],
            purpose="voice broadcast playback service",
        )
        vocab_terms.append("voice_broadcast_playback")
        # Force index finalization outside query latency measurement.
        corpus._ensure_ready()

        # 1. Hybrid BM25 + fuzzy query latency on 10,000 files must be < 50ms.
        queries = (
            ("voice broadcast playback", "packages/audio/src/playback/voice_broadcast_playback"),
            ("broadcst playbck", "packages/audio/src/playback/voice_broadcast_playback"),
            ("vbp", "packages/audio/src/playback/voice_broadcast_playback"),
        )
        for query, expected in queries:
            t0 = time.perf_counter()
            hits = corpus.search(query, top_k=10)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertTrue(hits, f"no hits for {query!r}")
            self.assertEqual(expected, hits[0].doc_id, f"wrong top hit for {query!r}")
            self.assertLess(elapsed_ms, 50.0, f"query {query!r} took {elapsed_ms:.2f}ms (> 50ms)")

        # 2. Trigram FuzzyIndex lookup vs O(N*M) Levenshtein full-dict scan (>10x faster).
        fuzzy_vocab = FuzzyIndex(vocab_terms)
        probe = "voice_broadcst_playbck"

        # Warm one call, then time 5 runs of FuzzyIndex vs 1 full Levenshtein scan.
        fuzzy_vocab.search(probe, top_k=5, min_score=0.70, include_subsequence=False)
        t_fuzzy_start = time.perf_counter()
        fuzzy_runs = 5
        for _ in range(fuzzy_runs):
            f_hits = fuzzy_vocab.search(probe, top_k=5, min_score=0.70, include_subsequence=False)
        t_fuzzy = (time.perf_counter() - t_fuzzy_start) / fuzzy_runs

        t_lev_start = time.perf_counter()
        best_lev = min(vocab_terms, key=lambda term: words.levenshtein(probe, term))
        t_lev = time.perf_counter() - t_lev_start

        self.assertEqual("voice_broadcast_playback", f_hits[0].term)
        self.assertEqual("voice_broadcast_playback", best_lev)
        speedup = t_lev / max(t_fuzzy, 1e-9)
        self.assertGreater(
            speedup,
            10.0,
            f"expected >10x speedup over Levenshtein scan, got {speedup:.1f}x "
            f"(fuzzy={t_fuzzy*1000:.2f}ms vs lev={t_lev*1000:.2f}ms)",
        )


if __name__ == "__main__":
    unittest.main()
