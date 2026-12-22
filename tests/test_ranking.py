"""
Pure-unit tests for the For You ranking helpers in backend/ranking.py.

No DB, no event loop: only the pure helpers are exercised, in the same
style as test_filter_intelligence.py.
"""

import unittest
from datetime import datetime, timedelta, timezone

from backend.ranking import (
    WEIGHTS,
    extract_interest_terms,
    keyword_overlap_score,
    normalize_affinity,
    recency_score,
    score_article,
    trending_score,
)

NOW = datetime(2026, 9, 8, 12, 0, 0, tzinfo=timezone.utc)


def hours_ago(hours: float) -> datetime:
    return NOW - timedelta(hours=hours)


class RecencyScoreTests(unittest.TestCase):
    def test_decay_doubles_every_half_life(self):
        self.assertAlmostEqual(recency_score(hours_ago(0), NOW), 1.0)
        self.assertAlmostEqual(recency_score(hours_ago(6), NOW), 2 ** (-0.5), places=6)
        self.assertAlmostEqual(recency_score(hours_ago(12), NOW), 0.5, places=6)
        self.assertAlmostEqual(recency_score(hours_ago(24), NOW), 0.25, places=6)

    def test_future_timestamp_clamps_to_one(self):
        self.assertAlmostEqual(recency_score(hours_ago(-3), NOW), 1.0)

    def test_missing_timestamp_scores_zero(self):
        self.assertEqual(recency_score(None, NOW), 0.0)

    def test_naive_datetimes_treated_as_utc(self):
        naive_now = datetime(2026, 9, 8, 12, 0, 0)
        naive_pub = naive_now - timedelta(hours=12)
        self.assertAlmostEqual(recency_score(naive_pub, naive_now), 0.5, places=6)


class NormalizeAffinityTests(unittest.TestCase):
    def test_empty_dict_scores_zero(self):
        self.assertEqual(normalize_affinity({}, 10.0), 0.0)

    def test_hottest_feed_is_one_and_others_scale(self):
        weights = {"feed_a": 10.0, "feed_b": 5.0, "feed_c": 0.0}
        self.assertAlmostEqual(normalize_affinity(weights, 10.0), 1.0)
        self.assertAlmostEqual(normalize_affinity(weights, 5.0), 0.5)
        self.assertAlmostEqual(normalize_affinity(weights, 2.5), 0.25)

    def test_unknown_feed_and_zero_weight_score_zero(self):
        weights = {"feed_a": 4.0}
        self.assertEqual(normalize_affinity(weights, 0.0), 0.0)
        self.assertEqual(normalize_affinity(weights, None), 0.0)

    def test_all_zero_weights_score_zero(self):
        self.assertEqual(normalize_affinity({"feed_a": 0.0}, 0.0), 0.0)

    def test_result_never_exceeds_one(self):
        self.assertEqual(normalize_affinity({"feed_a": 3.0}, 99.0), 1.0)


class ExtractInterestTermsTests(unittest.TestCase):
    def test_orders_by_frequency_with_alphabetical_ties(self):
        titles = [
            "Semiconductor fab expansion announced",
            "Semiconductor exports surge this quarter",
            "Semiconductor demand rises as exports climb",
            "Cricket team wins the final match",
            "Cricket board announces schedule",
            "Quantum computing breakthrough",
        ]
        terms = extract_interest_terms(titles)
        self.assertEqual(terms[0], "semiconductor")
        self.assertEqual(terms[1:3], ["cricket", "exports"])

    def test_drops_stopwords_and_short_tokens(self):
        titles = ["Semiconductor exports surge this quarter with the fab"]
        terms = extract_interest_terms(titles)
        self.assertNotIn("this", terms)      # stopword
        self.assertNotIn("with", terms)      # stopword
        self.assertNotIn("fab", terms)       # shorter than 4 letters
        self.assertIn("semiconductor", terms)
        self.assertIn("exports", terms)

    def test_repeats_within_one_title_count_once(self):
        terms = extract_interest_terms(
            ["Semiconductor semiconductor semiconductor rally"]
        )
        self.assertEqual(terms, ["rally", "semiconductor"])

    def test_limit_truncates(self):
        titles = [
            "Semiconductor fab expansion announced",
            "Semiconductor exports surge this quarter",
            "Semiconductor demand rises as exports climb",
            "Cricket team wins the final match",
            "Cricket board announces schedule",
        ]
        self.assertEqual(
            extract_interest_terms(titles, limit=3),
            ["semiconductor", "cricket", "exports"],
        )

    def test_empty_input_returns_empty(self):
        self.assertEqual(extract_interest_terms([]), [])
        self.assertEqual(extract_interest_terms(["", None]), [])


class KeywordOverlapScoreTests(unittest.TestCase):
    TERMS = ["semiconductor", "cricket", "exports", "quantum", "treaty"]

    def test_five_distinct_hits_is_full_score(self):
        text = "Semiconductor exports surge as cricket treaty quantum talks stall"
        self.assertAlmostEqual(keyword_overlap_score(text, self.TERMS), 1.0)

    def test_more_than_five_hits_still_capped_at_one(self):
        text = (
            "Semiconductor exports cricket quantum treaty rally plus "
            "semiconductor again cricket quantum treaty"
        )
        self.assertAlmostEqual(keyword_overlap_score(text, self.TERMS), 1.0)

    def test_partial_overlap_is_fractional(self):
        text = "Semiconductor exports climb"
        self.assertAlmostEqual(keyword_overlap_score(text, self.TERMS), 2 / 5)

    def test_denominator_shrinks_with_small_vocabulary(self):
        terms = ["semiconductor", "cricket", "exports"]
        self.assertAlmostEqual(keyword_overlap_score("Cricket wins", terms), 1 / 3)
        self.assertAlmostEqual(
            keyword_overlap_score("Semiconductor cricket exports", terms), 1.0
        )

    def test_empty_inputs_score_zero(self):
        self.assertEqual(keyword_overlap_score("", self.TERMS), 0.0)
        self.assertEqual(keyword_overlap_score("Semiconductor exports", []), 0.0)


class TrendingScoreTests(unittest.TestCase):
    TOP3 = ["blackout", "grid", "heatwave"]
    TOP10 = TOP3 + ["monsoon", "festival"]

    def test_top3_term_scores_one(self):
        self.assertEqual(trending_score("Massive blackout hits the grid", self.TOP3, self.TOP10), 1.0)

    def test_top10_only_term_scores_half(self):
        self.assertEqual(
            trending_score("Monsoon celebrations begin early", self.TOP3, self.TOP10), 0.5
        )

    def test_miss_scores_zero(self):
        self.assertEqual(trending_score("Quiet markets today", self.TOP3, self.TOP10), 0.0)

    def test_top3_wins_over_top10(self):
        title = "Blackout and monsoon chaos"
        self.assertEqual(trending_score(title, self.TOP3, self.TOP10), 1.0)

    def test_empty_trending_lists_score_zero(self):
        self.assertEqual(trending_score("Blackout chaos", [], []), 0.0)


class ScoreArticleTests(unittest.TestCase):
    def test_zero_signals_equals_recency_weight_only(self):
        score, reasons = score_article(NOW, NOW)
        self.assertAlmostEqual(score, WEIGHTS["recency"])
        self.assertEqual(reasons, ["Fresh"])

    def test_full_signal_sum_uses_weights(self):
        score, _ = score_article(
            NOW,
            NOW,
            affinity=1.0,
            keywords=1.0,
            trending=1.0,
            filter_match=1.0,
            filter_name="AI",
        )
        expected = (
            WEIGHTS["recency"]
            + WEIGHTS["affinity"]
            + WEIGHTS["keywords"]
            + WEIGHTS["trending"]
            + WEIGHTS["filter_match"]
        )
        self.assertAlmostEqual(score, expected)  # 40 + 25 + 20 + 10 + 5 = 100

    def test_each_component_contributes_its_weight(self):
        base_kwargs = dict(
            affinity=0.0, keywords=0.0, trending=0.0, filter_match=0.0
        )
        for name, value in [
            ("affinity", 1.0),
            ("keywords", 0.5),
            ("trending", 1.0),
            ("filter_match", 1.0),
        ]:
            without, _ = score_article(NOW, NOW, **base_kwargs)
            kwargs = dict(base_kwargs)
            kwargs[name] = value
            with_signal, _ = score_article(NOW, NOW, **kwargs)
            self.assertAlmostEqual(
                with_signal - without, WEIGHTS[name] * value, msg=name
            )

    def test_group_bonus_is_log2_scaled(self):
        plain, _ = score_article(NOW, NOW)
        pair, _ = score_article(NOW, NOW, group_size=2)
        octet, _ = score_article(NOW, NOW, group_size=8)
        self.assertAlmostEqual(pair - plain, 0.05 * 1)
        self.assertAlmostEqual(octet - plain, 0.05 * 3)

    def test_group_bonus_zero_for_singleton_or_bad_size(self):
        for size in (1, 0, -4):
            score, _ = score_article(NOW, NOW, group_size=size)
            self.assertAlmostEqual(score, WEIGHTS["recency"])

    def test_all_reasons_in_priority_order(self):
        _, reasons = score_article(
            NOW,
            NOW,
            affinity=1.0,
            keywords=1.0,
            trending=1.0,
            filter_match=1.0,
            filter_name="IPL",
            group_size=5,
        )
        self.assertEqual(
            reasons,
            [
                "From feeds you read",
                "Matches your interests",
                "Trending",
                "Matches filter 'IPL'",
                "Covered by 5 sources",
                "Fresh",
            ],
        )

    def test_reason_thresholds(self):
        _, low_affinity = score_article(NOW, NOW, affinity=0.29)
        self.assertNotIn("From feeds you read", low_affinity)
        _, hot = score_article(NOW, NOW, affinity=0.3)
        self.assertIn("From feeds you read", hot)

        _, low_keywords = score_article(NOW, NOW, keywords=0.19)
        self.assertNotIn("Matches your interests", low_keywords)
        _, interested = score_article(NOW, NOW, keywords=0.2)
        self.assertIn("Matches your interests", interested)

    def test_filter_reason_needs_a_name(self):
        _, reasons = score_article(NOW, NOW, filter_match=1.0)
        self.assertEqual(reasons, ["Fresh"])
        _, named = score_article(NOW, NOW, filter_match=1.0, filter_name="Space")
        self.assertEqual(named, ["Matches filter 'Space'", "Fresh"])

    def test_coverage_reason_requires_three_or_more(self):
        _, pair = score_article(NOW, NOW, group_size=2)
        self.assertNotIn("Covered by 2 sources", pair)
        _, trio = score_article(NOW, NOW, group_size=3)
        self.assertIn("Covered by 3 sources", trio)

    def test_fresh_reason_only_within_six_hours(self):
        _, borderline = score_article(hours_ago(6), NOW)
        self.assertIn("Fresh", borderline)
        _, stale = score_article(hours_ago(6.01), NOW)
        self.assertEqual(stale, [])

    def test_recency_component_decays_with_age(self):
        fresh, _ = score_article(NOW, NOW)
        half_life, _ = score_article(hours_ago(12), NOW)
        self.assertAlmostEqual(fresh - half_life, WEIGHTS["recency"] * 0.5)

    def test_missing_timestamp_still_scores_and_has_no_fresh_reason(self):
        score, reasons = score_article(None, NOW, group_size=4)
        self.assertAlmostEqual(score, 0.05 * 2)
        self.assertEqual(reasons, ["Covered by 4 sources"])


class WeightsContractTests(unittest.TestCase):
    def test_weights_match_spec(self):
        self.assertEqual(WEIGHTS["recency"], 40.0)
        self.assertEqual(WEIGHTS["affinity"], 25.0)
        self.assertEqual(WEIGHTS["keywords"], 20.0)
        self.assertEqual(WEIGHTS["trending"], 10.0)
        self.assertEqual(WEIGHTS["filter_match"], 5.0)
        self.assertEqual(WEIGHTS["group_bonus"], 0.05)


if __name__ == "__main__":
    unittest.main()
