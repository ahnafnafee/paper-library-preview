"""Page-level Boolean filters with semantic ranking of the matching clauses."""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache

import numpy as np

SYNTAX = re.compile(r'["“”&|]')
LEXEMES = re.compile(r'"(?:[^"\\]|\\["\\])*"|\|\||&&?|[()]|[^"&|()]+|["|]')
PRECEDENCE = {"||": 1, "&": 2}
TYPOGRAPHY = str.maketrans({"–": "-", "—": "-", "‑": "-", "‐": "-", "’": "'", "\u00ad": None})
STOP_WORDS = set("a an and are as at be by can did do does during for from had has have how in into is it of on or "
                 "the their these this to was were what when where which who will with would".split())


def normalize(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().translate(TYPOGRAPHY).split())


@lru_cache(maxsize=256)
def literal_pattern(text):
    escaped = re.escape(text)
    return re.compile((r"(?<!\w)" if text[0].isalnum() or text[0] == "_" else "") + escaped
                      + (r"(?!\w)" if text[-1].isalnum() or text[-1] == "_" else ""))


@dataclass(frozen=True)
class Clause:
    text: str
    quoted: bool

    @property
    def literals(self):
        folded = normalize(self.text)
        return (folded,) if self.quoted else tuple(re.findall(r"\w+(?:[-']\w+)*", folded))


@dataclass(frozen=True)
class SearchPlan:
    clauses: tuple[Clause, ...]
    postfix: tuple[int | str, ...] = ()

    @property
    def advanced(self):
        return bool(self.postfix)

    @property
    def semantic_texts(self):
        return tuple(clause.text for clause in self.clauses)

    @property
    def highlight_terms(self):
        return tuple(dict.fromkeys(
            value for clause in self.clauses for value in clause.literals
            if clause.quoted or value not in STOP_WORDS
        ))

    def score(self, similarities, passages, page_numbers):
        if not self.advanced:
            return similarities[:, 0]
        masks = []
        for clause in self.clauses:
            patterns = [literal_pattern(word) for word in clause.literals]
            matches = np.fromiter(
                (all(pattern.search(text) is not None for pattern in patterns) for text in passages),
                dtype=bool, count=len(passages),
            )
            masks.append(matches[page_numbers])
        stack = []
        for item in self.postfix:
            if isinstance(item, int):
                stack.append(np.where(masks[item], similarities[:, item], -np.inf))
                continue
            right, left = stack.pop(), stack.pop()
            stack.append(np.maximum(left, right) if item == "||" else (left + right) / 2)
        return stack[0]


@lru_cache(maxsize=64)
def parse_query(query):
    query = query.strip()
    if not query:
        raise ValueError("Enter a search query.")
    if not SYNTAX.search(query):
        return SearchPlan((Clause(query, False),))

    clauses, output, operators = [], [], []
    query = query.replace("“", '"').replace("”", '"')
    want_value = True

    def push_operator(operator):
        while operators and operators[-1] != "(" and PRECEDENCE[operators[-1]] >= PRECEDENCE[operator]:
            output.append(operators.pop())
        operators.append(operator)

    for token in LEXEMES.findall(query):
        token = token.strip()
        if not token:
            continue
        if token in {'"', "|"}:
            raise ValueError('Close quoted phrases with ". Use || for OR.')
        if token in {"&", "&&", "||"}:
            if want_value:
                raise ValueError(f"Add a term before {token}.")
            push_operator("||" if token == "||" else "&")
            want_value = True
        elif token == "(":
            if not want_value:
                push_operator("&")
            operators.append(token)
            want_value = True
        elif token == ")":
            if want_value or "(" not in operators:
                raise ValueError("Check the terms inside parentheses.")
            while operators[-1] != "(":
                output.append(operators.pop())
            operators.pop()
        else:
            if not want_value:
                push_operator("&")
            quoted = token.startswith('"')
            text = re.sub(r'\\(["\\])', r'\1', token[1:-1]).strip() if quoted else token
            clause = Clause(text, quoted)
            if not text or not clause.literals or not any(char.isalnum() for char in text):
                raise ValueError("Add a word or phrase to search for.")
            if clause not in clauses:
                clauses.append(clause)
            output.append(clauses.index(clause))
            want_value = False
    if want_value:
        raise ValueError("The search ends before the next term.")
    if "(" in operators:
        raise ValueError("Close the open parenthesis.")
    output.extend(reversed(operators))
    return SearchPlan(tuple(clauses), tuple(output))


def indexed_passages(entries):
    """Rejoin overlapping chunks and keep unrelated passages separated."""
    page_ids, locations, groups = {}, [], defaultdict(list)
    for record, entry in entries:
        key = (record["file"], entry["page"])
        index = page_ids.setdefault(key, len(page_ids))
        locations.append(index)
        if entry["text"]:
            groups[index, entry["kind"]].append(normalize(entry["text"]).split())
    pages = [[] for _ in page_ids]
    for (index, kind), chunks in groups.items():
        combined = chunks[0].copy()
        if kind in {"text", "ocr", "context"}:
            last = chunks[0]
            for words in chunks[1:]:
                width = next((i for i in range(min(len(last), len(words)), 7, -1)
                              if last[-i:] == words[:i]), 0)
                if not width:
                    combined.append("\0")
                combined.extend(words[width:])
                last = words
        else:
            combined = ["\0".join(" ".join(words) for words in chunks)]
        pages[index].append(" ".join(combined))
    return ["\0".join(parts) for parts in pages], np.asarray(locations, dtype=np.int32)
