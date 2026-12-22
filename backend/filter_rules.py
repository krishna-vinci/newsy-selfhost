"""
Rule parser and pg_search query renderer for article filters.

Users write rules in a small boolean grammar:

    semiconductor AND (india OR cabinet) NOT cricket
    title:"quarterly results" AND source:reuters
    -ipl -cricket
    re:(sponsored|promoted)          # regex escape hatch (Python-side)

Grammar:
    expression  : or_expr
    or_expr     : and_expr (OR and_expr)*
    and_expr    : unary (AND? unary)*          # AND is implicit between neighbors
    unary       : NOT unary | '-' unary | atom
    atom        : '(' or_expr ')' | phrase | term
    phrase      : [field:]'"'words'"'
    term        : [field:]word | re:(pattern) | re:pattern

Fields: title, description, source, category. Bare terms search
title + description. Word forms are matched by the search index's
stemmer (run matches running). Negation renders as the pg_search '-'
prefix (the NOT keyword is not supported by pg_search query strings).

`re:(...)` clauses are evaluated in Python (never sent to the index) and
are only allowed as top-level AND members — they cannot sit inside NOT,
OR, or parentheses. A compiled rule therefore has two parts:
  - dsl:      a pg_search query string (None when the rule is regex-only)
  - regex_fn: a callable(title, description) -> bool (None when no regex)
An article matches a rule iff BOTH the DSL part (via the search index)
and the regex part (via Python) match.

Pure module: no DB, no network. Fully unit-testable.
"""

from __future__ import annotations

import re
from typing import Callable, Optional

FIELDS = ("title", "description", "source", "category")
_REGEX_PREFIX = "re:"

# A word: letters/digits (unicode) with internal hyphens or apostrophes.
_WORD_RE = re.compile(r"[^\W_]+(?:[-'@.][^\W_]+)*", re.UNICODE)


class RuleSyntaxError(ValueError):
    """Raised when a rule cannot be parsed or rendered."""


# --------------------------------------------------------------------------
# AST
# --------------------------------------------------------------------------

class Term:
    def __init__(self, text: str, field: Optional[str] = None):
        self.text = text
        self.field = field


class Phrase:
    def __init__(self, text: str, field: Optional[str] = None):
        self.text = text
        self.field = field


class Regex:
    def __init__(self, pattern: str, compiled: "re.Pattern[str]"):
        self.pattern = pattern
        self.compiled = compiled


class Not:
    def __init__(self, child):
        self.child = child


class And:
    def __init__(self, children: list):
        self.children = children


class Or:
    def __init__(self, children: list):
        self.children = children


# --------------------------------------------------------------------------
# Lexer
# --------------------------------------------------------------------------

def _lex(value: str) -> list[tuple[str, str]]:
    """Return (kind, text) tokens. Kinds: LPAREN RPAREN AND OR NOT PHRASE TERM."""
    tokens: list[tuple[str, str]] = []
    i, n = 0, len(value)
    while i < n:
        ch = value[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "(":
            tokens.append(("LPAREN", ch))
            i += 1
            continue
        if ch == ")":
            tokens.append(("RPAREN", ch))
            i += 1
            continue
        if ch == '"':
            end = value.find('"', i + 1)
            if end == -1:
                raise RuleSyntaxError("Unclosed quote — add a closing \" to the phrase.")
            tokens.append(("PHRASE", value[i + 1 : end]))
            i = end + 1
            continue
        if ch == "-":
            tokens.append(("NOT", "-"))
            i += 1
            continue
        word_match = _WORD_RE.match(value, i)
        # A word may also start with a field prefix + colon, or re:( / re:word
        if word_match:
            word = word_match.group(0)
            j = word_match.end()
            upper = word.upper()
            if j < n and value[j] == ":":
                rest = value[j + 1 :]
                if word.lower() == _REGEX_PREFIX[:-1]:
                    if rest.startswith("("):
                        close = rest.find(")")
                        if close == -1:
                            raise RuleSyntaxError("Unclosed '(' after re: — close the regex group.")
                        tokens.append(("TERM", f"re:{rest[1:close]}"))
                        i = j + 1 + close + 1
                        continue
                    m2 = _WORD_RE.match(value, j + 1)
                    if not m2:
                        raise RuleSyntaxError("re: must be followed by a regex pattern.")
                    tokens.append(("TERM", f"re:{m2.group(0)}"))
                    i = m2.end()
                    continue
                if word.lower() in FIELDS:
                    if rest.startswith('"'):
                        end = value.find('"', j + 2)
                        if end == -1:
                            raise RuleSyntaxError("Unclosed quote — add a closing \" to the phrase.")
                        tokens.append(("PHRASE", f"{word.lower()}:{value[j + 2 : end]}"))
                        i = end + 1
                        continue
                    m2 = _WORD_RE.match(value, j + 1)
                    if m2:
                        tokens.append(("TERM", f"{word.lower()}:{m2.group(0)}"))
                        i = m2.end()
                        continue
                    raise RuleSyntaxError(f"'{word}:' must be followed by a word or \"phrase\".")
            if upper == "AND":
                tokens.append(("AND", word))
            elif upper == "OR":
                tokens.append(("OR", word))
            elif upper == "NOT":
                tokens.append(("NOT", word))
            else:
                tokens.append(("TERM", word))
            i = j
            continue
        raise RuleSyntaxError(f"Unexpected character '{ch}' in rule.")
    return tokens


# --------------------------------------------------------------------------
# Parser (recursive descent) -> AST
# --------------------------------------------------------------------------

class _Parser:
    def __init__(self, tokens: list[tuple[str, str]]):
        self.tokens = tokens
        self.pos = 0

    def peek(self) -> Optional[tuple[str, str]]:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def next(self) -> tuple[str, str]:
        token = self.peek()
        if token is None:
            raise RuleSyntaxError("Unexpected end of rule.")
        self.pos += 1
        return token

    def parse(self):
        if not self.tokens:
            raise RuleSyntaxError("Rule is empty.")
        node = self.parse_or()
        if self.peek() is not None:
            raise RuleSyntaxError(f"Unexpected '{self.peek()[1]}' — check operators and parentheses.")
        return node

    def parse_or(self):
        children = [self.parse_and()]
        while self.peek() and self.peek()[0] == "OR":
            self.next()
            children.append(self.parse_and())
        return children[0] if len(children) == 1 else Or(children)

    def parse_and(self):
        children = [self.parse_unary()]
        while True:
            token = self.peek()
            if token is None:
                break
            if token[0] == "AND":
                self.next()
                children.append(self.parse_unary())
            elif token[0] in ("TERM", "PHRASE", "LPAREN", "NOT"):
                # implicit AND between neighbouring atoms
                children.append(self.parse_unary())
            else:
                break
        return children[0] if len(children) == 1 else And(children)

    def parse_unary(self):
        token = self.peek()
        if token and token[0] == "NOT":
            self.next()
            return Not(self.parse_unary())
        return self.parse_atom()

    def parse_atom(self):
        kind, text = self.next()
        if kind == "LPAREN":
            node = self.parse_or()
            closing = self.next()
            if closing[0] != "RPAREN":
                raise RuleSyntaxError("Missing closing ')'.")
            if isinstance(node, Regex):
                raise RuleSyntaxError(
                    "A re:(...) clause cannot sit inside parentheses — keep it as a top-level AND member."
                )
            return node
        if kind == "PHRASE":
            if ":" in text:
                field, words = text.split(":", 1)
            else:
                field, words = None, text
            if not _WORD_RE.search(words):
                raise RuleSyntaxError("Phrase contains no usable words.")
            return Phrase(words, field)
        if kind == "TERM":
            if text.startswith(_REGEX_PREFIX):
                pattern = text[len(_REGEX_PREFIX):]
                try:
                    compiled = re.compile(pattern, re.IGNORECASE)
                except re.error as exc:
                    raise RuleSyntaxError(f"Invalid regex: {exc}") from exc
                if not compiled.pattern:
                    raise RuleSyntaxError("Regex pattern is empty.")
                return Regex(compiled.pattern, compiled)
            if ":" in text:
                field, word = text.split(":", 1)
            else:
                field, word = None, text
            return Term(word, field)
        raise RuleSyntaxError(f"Unexpected '{text}' — expected a term, phrase, or '('.")


# --------------------------------------------------------------------------
# Post-parse validation: regex placement
# --------------------------------------------------------------------------

def _validate_regex_placement(node, under_not: bool = False, in_or: bool = False,
                              depth: int = 0) -> None:
    if isinstance(node, Regex):
        if under_not:
            raise RuleSyntaxError("A re:(...) clause cannot be negated — invert the pattern instead.")
        if in_or or depth > 1:
            raise RuleSyntaxError(
                "A re:(...) clause can only be a top-level AND member — "
                "move it out of parentheses/OR groups."
            )
    elif isinstance(node, Not):
        _validate_regex_placement(node.child, under_not=True, in_or=in_or, depth=depth)
    elif isinstance(node, And):
        for child in node.children:
            _validate_regex_placement(child, under_not, in_or, depth + 1)
    elif isinstance(node, Or):
        for child in node.children:
            _validate_regex_placement(child, under_not, in_or=True, depth=depth + 1)


# --------------------------------------------------------------------------
# Rendering to pg_search query string
# --------------------------------------------------------------------------

def _field_term(field: Optional[str], text: str) -> str:
    target = field if field else None
    if target:
        return f"{target}:{text}"
    return text  # caller wraps bare terms in a title/description disjunction


def _render(node, top: bool = True) -> Optional[str]:
    """Render an AST node to a pg_search query string (None if regex-only)."""
    if isinstance(node, Regex):
        return None
    if isinstance(node, Term):
        rendered = _field_term(node.field, node.text.lower())
        if node.field:
            return rendered
        return f"(title:{rendered} OR description:{rendered})"
    if isinstance(node, Phrase):
        quoted = '"' + " ".join(_WORD_RE.findall(node.text.lower())) + '"'
        if node.field:
            return f"{node.field}:{quoted}"
        return f'(title:{quoted} OR description:{quoted})'
    if isinstance(node, Not):
        child = _render(node.child, top=False)
        if child is None:
            return None
        return f"-{child}"
    if isinstance(node, And):
        parts = [p for p in (_render(c, top=False) for c in node.children) if p]
        if not parts:
            return None
        joined = " AND ".join(parts)
        return joined if top else f"({joined})"
    if isinstance(node, Or):
        parts = [p for p in (_render(c, top=False) for c in node.children) if p]
        if not parts:
            return None
        joined = " OR ".join(parts)
        return f"({joined})"
    raise RuleSyntaxError("Unknown rule node.")


def _collect_regex(node, out: list) -> None:
    if isinstance(node, Regex):
        out.append(node)
    elif isinstance(node, Not):
        # negated regex is rejected by validation; nothing to collect
        pass
    elif isinstance(node, (And, Or)):
        for child in node.children:
            _collect_regex(child, out)


def _strip_regex(node):
    """Remove Regex leaves from an AND tree; return the remaining AST or None."""
    if isinstance(node, Regex):
        return None
    if isinstance(node, Not):
        stripped = _strip_regex(node.child)
        return None if stripped is None else Not(stripped)
    if isinstance(node, And):
        kept = [s for s in (_strip_regex(c) for c in node.children) if s is not None]
        if not kept:
            return None
        return kept[0] if len(kept) == 1 else And(kept)
    if isinstance(node, Or):
        kept = [s for s in (_strip_regex(c) for c in node.children) if s is not None]
        if not kept:
            return None
        return kept[0] if len(kept) == 1 else Or(kept)
    return node


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------

class CompiledRule:
    """A parsed rule: pg_search DSL string + optional Python regex predicate."""

    def __init__(self, dsl: Optional[str], regex_fn: Optional[Callable[[str, str], bool]],
                 regexes: list[Regex]):
        self.dsl = dsl
        self.regex_fn = regex_fn
        self.regexes = regexes

    @property
    def regex_only(self) -> bool:
        return self.regex_fn is not None and self.dsl is None


def _regex_fn_from(regexes: list[Regex]) -> Callable[[str, str], bool]:
    compiled = [r.compiled for r in regexes]

    def predicate(title: str, description: str) -> bool:
        haystack = f"{title or ''} {description or ''}"
        return all(pattern.search(haystack) for pattern in compiled)

    return predicate


def _has_positive_term(node, under_not: bool = False) -> bool:
    """True when at least one non-regex term sits outside a NOT."""
    if isinstance(node, Regex):
        return False
    if isinstance(node, Term):
        return not under_not
    if isinstance(node, Phrase):
        return not under_not
    if isinstance(node, Not):
        return _has_positive_term(node.child, under_not=True)
    if isinstance(node, (And, Or)):
        return any(_has_positive_term(c, under_not) for c in node.children)
    return False


def _negation_field_terms(node, out: list) -> None:
    """Expand a negand into per-field negated terms (pg_search pure negation
    only parses after a match-all `*`, and per-field negations are the
    empirically verified form)."""
    if isinstance(node, Term):
        if node.field:
            out.append(f"-{node.field}:{node.text.lower()}")
        else:
            out.append(f"-title:{node.text.lower()}")
            out.append(f"-description:{node.text.lower()}")
    elif isinstance(node, Phrase):
        quoted = '"' + " ".join(_WORD_RE.findall(node.text.lower())) + '"'
        if node.field:
            out.append(f"-{node.field}:{quoted}")
        else:
            out.append(f"-title:{quoted}")
            out.append(f"-description:{quoted}")
    elif isinstance(node, (And, Or)):
        for child in node.children:
            _negation_field_terms(child, out)
    # Regex negands are rejected by validation before we get here.


def _collect_negations(node, out: list) -> None:
    """Collect every negand of the AST's NOT nodes into `out`."""
    if isinstance(node, Not):
        _negation_field_terms(node.child, out)
    elif isinstance(node, (And, Or)):
        for child in node.children:
            _collect_negations(child, out)


def compile_rule(value: str, allow_pure_negation: bool = False) -> CompiledRule:
    """
    Parse a user rule. Raises RuleSyntaxError (a ValueError) with a
    human-readable message on any syntax problem.

    allow_pure_negation renders exclusion-only rules (e.g. `-cricket`) as a
    pg_search match-all plus per-field negations — used by keep-only filters,
    where "everything except" is the point.
    """
    ast = _Parser(_lex(value or "")).parse()
    _validate_regex_placement(ast)
    regexes: list[Regex] = []
    _collect_regex(ast, regexes)
    dsl_ast = _strip_regex(ast)
    dsl = _render(dsl_ast) if dsl_ast is not None else None
    regex_fn = _regex_fn_from(regexes) if regexes else None
    if dsl is None and regex_fn is None:
        raise RuleSyntaxError("Rule matches nothing — add at least one term.")
    if dsl is not None and not _has_positive_term(dsl_ast):
        negations: list[str] = []
        _collect_negations(dsl_ast, negations)
        if allow_pure_negation and negations:
            dsl = "* " + " ".join(negations)
        else:
            raise RuleSyntaxError(
                "Rule needs at least one positive term — a rule of only exclusions "
                "(-word) would match nothing."
            )
    return CompiledRule(dsl=dsl, regex_fn=regex_fn, regexes=regexes)


def parse_rule_lenient(value: str) -> Optional[str]:
    """
    Legacy-safe rendering: AND of all words, bare (title/description scoped).
    Used to backfill existing filters whose text may not parse under the
    full grammar. Returns None when there are no usable words.
    """
    words = _WORD_RE.findall(value or "")
    words = [w for w in words if w.upper() not in ("AND", "OR", "NOT")]
    if not words:
        return None
    return " AND ".join(
        f"(title:{w.lower()} OR description:{w.lower()})" for w in words
    )


# --------------------------------------------------------------------------
# Pure helpers shared by search/filter pipelines (kept here so they stay
# unit-testable without the full app import chain)
# --------------------------------------------------------------------------

FUZZY_MIN_TOKEN_LEN = 4
# Shared with main.py and the external API: the exact search retries once at
# this edit distance when it returns fewer than this many hits.
FUZZY_TRIGGER_RESULTS = 3
FUZZY_DISTANCE = 1


def split_search_query(query: str) -> tuple[list[str], str]:
    """
    Split a rule query into fuzzy-eligible loose tokens and the residual text.
    Loose tokens: bare, non-negated, non-fielded, non-quoted words of >=4 chars.
    Everything else (phrases, field:term, re:(...), operators, parens) is kept
    verbatim in the residual so exact semantics survive the fuzzy retry.
    """
    loose: list[str] = []
    residual_pieces: list[str] = []
    for piece in re.findall(r'"[^"]*"|\S+', query):
        word = piece.strip("()").lower()
        is_loose = (
            not piece.startswith('"')
            and ":" not in piece
            and not piece.startswith("-")
            and word not in ("and", "or", "not")
            and word.isalnum()
            and len(word) >= FUZZY_MIN_TOKEN_LEN
        )
        if is_loose:
            loose.append(word)
        else:
            residual_pieces.append(piece)
    return loose, " ".join(residual_pieces)


# Kept as an alias for internal callers that predate the public name.
_split_search_query = split_search_query


def evaluate_keep_cull(keep_filter_count: int, keep_matched: bool) -> str:
    """
    Pure decision core for keep-only (inverse mute) filters.

    Returns:
        "pass" — no keep filters in scope: run the normal pipeline.
        "keep" — keep filters exist and the article matched one: record, run
                 the normal pipeline (mute still beats keep downstream).
        "cull" — keep filters exist and nothing matched: silently mark read.
    """
    if keep_filter_count <= 0:
        return "pass"
    return "keep" if keep_matched else "cull"
