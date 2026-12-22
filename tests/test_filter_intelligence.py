import unittest
from datetime import datetime, timedelta, timezone

from backend.filter_rules import (
    CompiledRule,
    RuleSyntaxError,
    compile_rule,
    evaluate_keep_cull,
    parse_rule_lenient,
    split_search_query,
)
from backend.story_dedup import canonicalize_url
from backend.trending import score_terms, tokenize


class FilterRuleParserTests(unittest.TestCase):
    def test_boolean_and_not_with_parens(self):
        rule = compile_rule("semiconductor AND (india OR cabinet) NOT cricket")
        self.assertEqual(
            rule.dsl,
            "(title:semiconductor OR description:semiconductor) AND "
            "((title:india OR description:india) OR (title:cabinet OR description:cabinet)) "
            "AND -(title:cricket OR description:cricket)",
        )

    def test_field_scoped_terms_and_phrase(self):
        rule = compile_rule('title:"quarterly results" AND source:reuters')
        self.assertEqual(rule.dsl, 'title:"quarterly results" AND source:reuters')

    def test_case_insensitive_and_word_lowering(self):
        rule = compile_rule("Category:Tech AND Flying")
        self.assertEqual(rule.dsl, "category:tech AND (title:flying OR description:flying)")

    def test_regex_clause_stays_out_of_dsl(self):
        rule = compile_rule("re:(sponsored|promoted) AND tech")
        self.assertEqual(rule.dsl, "(title:tech OR description:tech)")
        self.assertIsNotNone(rule.regex_fn)
        self.assertTrue(rule.regex_fn("Sponsored post", "tech news"))
        self.assertFalse(rule.regex_fn("Regular news", "tech news"))

    def test_regex_only_rule_has_no_dsl(self):
        rule = compile_rule("re:sponsored")
        self.assertIsNone(rule.dsl)
        self.assertTrue(rule.regex_only)
        self.assertTrue(rule.regex_fn("A sponsored article", ""))

    def test_negated_group_renders_minus_parens(self):
        rule = compile_rule("-(ipl OR cricket) AND sports")
        self.assertEqual(
            rule.dsl,
            "-((title:ipl OR description:ipl) OR (title:cricket OR description:cricket)) "
            "AND (title:sports OR description:sports)",
        )

    def test_hyphenated_words_stay_intact(self):
        rule = compile_rule("covid-19 vaccine")
        self.assertIn("title:covid-19", rule.dsl)

    def test_pure_negation_is_rejected(self):
        with self.assertRaises(RuleSyntaxError):
            compile_rule("-ipl -cricket")

    def test_syntax_errors(self):
        cases = {
            "(unclosed": "end of rule",
            "a AND": "end of rule",
            'title:"unclosed': "Unclosed quote",
            "a AND OR b": "Unexpected",
            "": "empty",
            "re:(unclosed": "Unclosed",
        }
        for text, message in cases.items():
            with self.assertRaises(RuleSyntaxError, msg=text):
                compile_rule(text)

    def test_regex_cannot_be_negated_or_nested(self):
        with self.assertRaises(RuleSyntaxError):
            compile_rule("NOT re:sponsored")
        with self.assertRaises(RuleSyntaxError):
            compile_rule("a OR re:sponsored")
        with self.assertRaises(RuleSyntaxError):
            compile_rule("(re:sponsored)")

    def test_invalid_regex_pattern_rejected(self):
        with self.assertRaises(RuleSyntaxError):
            compile_rule("re:(bad*[")

    def test_lenient_fallback_ands_words(self):
        self.assertEqual(
            parse_rule_lenient("india, cricket news"),
            "(title:india OR description:india) AND "
            "(title:cricket OR description:cricket) AND "
            "(title:news OR description:news)",
        )
        self.assertIsNone(parse_rule_lenient("NOT AND"))
        self.assertIsNone(parse_rule_lenient(""))


class CanonicalUrlTests(unittest.TestCase):
    def test_strips_tracking_params_and_fragment(self):
        self.assertEqual(
            canonicalize_url(
                "https://Example.com/path/article?utm_source=x&utm_medium=y&id=7&fbclid=zz#top"
            ),
            "https://example.com/path/article?id=7",
        )

    def test_sorts_params_and_lowercases_host(self):
        self.assertEqual(
            canonicalize_url("https://News.Example.org/a?b=2&a=1"),
            "https://news.example.org/a?a=1&b=2",
        )

    def test_passthrough_on_garbage(self):
        self.assertEqual(canonicalize_url("not a url"), "not a url")
        self.assertEqual(canonicalize_url(""), "")


class TrendingTests(unittest.TestCase):
    def test_tokenize_lowercases_and_drops_stopwords(self):
        tokens = tokenize("The Semiconductor Industry Announces Quarterly Results")
        self.assertIn("semiconductor", tokens)
        self.assertIn("quarterly", tokens)
        self.assertIn("announces", tokens)
        self.assertNotIn("the", tokens)

    def test_spiking_terms_trend_and_common_terms_do_not(self):
        recent = [("S%d" % i, "semiconductor fab plant expansion %d" % i) for i in range(5)]
        baseline = [("S%d" % i, "routine market coverage number %d" % i) for i in range(40)]
        results = score_terms(recent, baseline)

        terms = {r["term"] for r in results}
        self.assertIn("semiconductor", terms)
        self.assertIn("expansion", terms)
        for row in results:
            self.assertGreaterEqual(row["article_count"], 3)
            self.assertGreaterEqual(row["source_count"], 2)

    def test_low_volume_terms_do_not_trend(self):
        recent = [("S1", "quantum breakthrough announced"), ("S2", "quantum computing note")]
        results = score_terms(recent, [])
        self.assertEqual(results, [])

    def test_recency_ordering_prefers_bigger_spikes(self):
        big = [("S%d" % i, "blackout grid failure emergency %d" % i) for i in range(8)]
        small = [("S1", "festival celebrations begin today")]
        results = score_terms(big + small, [])
        # all top terms come from the 8-article spike; the single-article
        # term never surfaces
        self.assertGreater(len(results), 0)
        self.assertNotIn("festival", {r["term"] for r in results})
        self.assertIn("blackout", {r["term"] for r in results})


if __name__ == "__main__":
    unittest.main()

class KeepOnlyRuleTests(unittest.TestCase):
    def test_pure_negation_rejected_by_default(self):
        with self.assertRaises(RuleSyntaxError):
            compile_rule("-cricket")

    def test_pure_negation_renders_match_all_form(self):
        rule = compile_rule("-cricket", allow_pure_negation=True)
        self.assertEqual(rule.dsl, "* -title:cricket -description:cricket")

    def test_pure_negation_multiple_terms(self):
        rule = compile_rule("-ai OR -rust", allow_pure_negation=True)
        self.assertEqual(
            rule.dsl,
            "* -title:ai -description:ai -title:rust -description:rust",
        )

    def test_pure_negation_phrase(self):
        rule = compile_rule('-"machine learning"', allow_pure_negation=True)
        self.assertEqual(
            rule.dsl,
            '* -title:"machine learning" -description:"machine learning"',
        )

    def test_mixed_rule_ignores_allow_flag(self):
        rule = compile_rule("rust -cricket", allow_pure_negation=True)
        self.assertTrue(rule.dsl.startswith("(title:rust OR description:rust)"))

    def test_regex_plus_negation_keeps_regex_fn(self):
        rule = compile_rule("re:(foo|bar) -spam", allow_pure_negation=True)
        self.assertEqual(rule.dsl, "* -title:spam -description:spam")
        self.assertIsNotNone(rule.regex_fn)
        self.assertTrue(rule.regex_fn("has foo", ""))
        self.assertFalse(rule.regex_fn("nothing", ""))


class KeepCullDecisionTests(unittest.TestCase):
    def test_no_keep_filters_passes_through(self):
        self.assertEqual(evaluate_keep_cull(0, keep_matched=False), "pass")
        self.assertEqual(evaluate_keep_cull(0, keep_matched=True), "pass")

    def test_keep_filters_without_match_culls(self):
        self.assertEqual(evaluate_keep_cull(2, keep_matched=False), "cull")

    def test_keep_filters_with_match_keeps(self):
        self.assertEqual(evaluate_keep_cull(2, keep_matched=True), "keep")


class FuzzyTokenSplitTests(unittest.TestCase):
    def test_loose_tokens_extracted(self):
        loose, residual = split_search_query("golang paraddb")
        self.assertEqual(loose, ["golang", "paraddb"])
        self.assertEqual(residual, "")

    def test_structured_parts_stay_in_residual(self):
        loose, residual = split_search_query('title:rust gorlam "machine learning"')
        self.assertEqual(loose, ["gorlam"])
        self.assertIn("title:rust", residual)
        self.assertIn('"machine learning"', residual)

    def test_short_words_operators_and_negations_not_loose(self):
        loose, residual = split_search_query("go AND -editorial OR re:(foo|bar)")
        self.assertEqual(loose, [])
        self.assertNotEqual(residual, "")
