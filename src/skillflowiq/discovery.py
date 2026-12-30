"""Tool and Skill retrieval: fielded BM25 with explicit fallbacks. No model and no network."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from .context import ContextBudget, size_of

_WORD = re.compile(r"[a-z0-9]+")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_STOP = frozenset(
    "a an and are as at be by can do each for from get give i if in into is it its me my of on or our "
    "please that the them then these this to up use used using want we what when which will with you your".split())


def _stem(word: str) -> str:
    for suffix in ("ations", "ation", "ings", "ing", "ies", "ers", "ed", "es", "er", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            word = word[: -len(suffix)] + ("y" if suffix == "ies" else "")
            break
    return word[:-1] if word.endswith("e") and len(word) > 3 else word  # so "files" and "file" agree


def tokenize(text: str) -> list[str]:
    words = _WORD.findall(_CAMEL.sub(" ", text).lower())
    return [_stem(w) for w in words if w not in _STOP]


def _trigrams(text: str) -> set[str]:
    joined = " ".join(_WORD.findall(text.lower()))
    return {joined[i : i + 3] for i in range(len(joined) - 2)}


@dataclass(frozen=True)
class Hit:
    name: str
    score: float
    via: str  # "bm25" or "trigram"


@dataclass
class Selection:
    query: str
    hits: list[Hit]
    definitions: list[dict[str, Any]]
    dropped_for_budget: list[str] = field(default_factory=list)
    fallback: str | None = None


class SearchIndex:
    """An inverted index over named documents with weighted fields."""

    K1, B = 1.2, 0.6

    def __init__(self, docs: Iterable[tuple[str, dict[str, tuple[str, float]]]]) -> None:
        self.names: list[str] = []
        self.postings: dict[str, list[tuple[int, float]]] = defaultdict(list)
        self.grams: dict[str, list[int]] = defaultdict(list)
        self.gram_len: list[int] = []
        lengths: list[float] = []
        for name, fields in docs:
            i = len(self.names)
            self.names.append(name)
            weights: Counter[str] = Counter()
            for text, weight in fields.values():
                for tok in tokenize(text):
                    weights[tok] += weight  # type: ignore[assignment]
            for tok, w in weights.items():
                self.postings[tok].append((i, w))
            lengths.append(sum(weights.values()))
            grams = _trigrams(" ".join(text for text, _ in fields.values()))
            self.gram_len.append(len(grams))
            for g in grams:
                self.grams[g].append(i)
        avg = (sum(lengths) / len(lengths)) if lengths else 1.0
        self._norm = [self.K1 * (1 - self.B + self.B * n / avg) for n in lengths]

    def search(self, query: str, k: int = 5) -> list[Hit]:
        scores: dict[int, float] = defaultdict(float)
        total = len(self.names)
        for tok in set(tokenize(query)):
            plist = self.postings.get(tok)
            if not plist:
                continue
            idf = math.log(1 + (total - len(plist) + 0.5) / (len(plist) + 0.5))
            for i, w in plist:
                scores[i] += idf * w * (self.K1 + 1) / (w + self._norm[i])
        ranked = sorted(scores.items(), key=lambda t: (-t[1], self.names[t[0]]))[:k]
        return [Hit(self.names[i], round(s, 4), "bm25") for i, s in ranked]

    def fuzzy(self, query: str, k: int = 5, floor: float = 0.12) -> list[Hit]:
        """Character-trigram overlap: catches typos and inflections that the stemmer misses."""
        q = _trigrams(query)
        if not q:
            return []
        overlap: Counter[int] = Counter()
        for g in q:
            overlap.update(self.grams.get(g, ()))
        scored = [(n / math.sqrt(len(q) * max(self.gram_len[i], 1)), i) for i, n in overlap.items()]
        ranked = sorted(((s, i) for s, i in scored if s >= floor), key=lambda t: (-t[0], self.names[t[1]]))[:k]
        return [Hit(self.names[i], round(s, 4), "trigram") for s, i in ranked]


def tool_definition(name: str, description: str, input_schema: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "description": description, "inputSchema": input_schema}


class ToolIndex:
    """Capability index over `server/tool` definitions."""

    def __init__(self, definitions: Iterable[dict[str, Any]]) -> None:
        self.definitions = {d["name"]: d for d in definitions}
        self.index = SearchIndex(
            (name, {
                "name": (name, 2.0),
                "description": (d.get("description") or "", 1.0),
                "params": (" ".join((d.get("inputSchema") or {}).get("properties", {})), 0.5),
            }) for name, d in self.definitions.items())

    def __len__(self) -> int:
        return len(self.definitions)

    def full_catalog_bytes(self) -> int:
        return size_of(list(self.definitions.values()))

    def select(self, query: str, k: int = 5, budget: ContextBudget | None = None) -> Selection:
        """Return only the best definitions that also fit in the context budget.

        Fallback order: BM25, then trigram similarity, then server names only so the caller can
        ask a better question. A miss is always visible; it is never padded with random tools.
        """
        hits, fallback = self.index.search(query, k), None
        if not hits:
            hits, fallback = self.index.fuzzy(query, k), "trigram"
        if not hits:
            return Selection(query, [], [], fallback="servers")
        out = Selection(query, hits, [], fallback=fallback)
        for hit in hits:
            definition = self.definitions[hit.name]
            if budget is None:
                out.definitions.append(definition)
            elif budget.fits(definition):
                budget.charge("tool_definitions", definition)
                out.definitions.append(definition)
            else:
                out.dropped_for_budget.append(hit.name)
        return out

    def servers(self) -> list[str]:
        return sorted({n.split("/", 1)[0] for n in self.definitions})
