"""Context accounting. Bytes are measured; tokens are only ever an estimate and are labelled so."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .canonical import canonical
from .errors import BudgetExceeded

BYTES_PER_TOKEN = 4  # rough English/JSON heuristic, NOT a tokenizer


def size_of(value: Any) -> int:
    return len((value if isinstance(value, str) else canonical(value)).encode())


def estimate_tokens(n_bytes: int) -> int:
    return round(n_bytes / BYTES_PER_TOKEN)


@dataclass
class ContextBudget:
    """Tracks everything placed in front of a model, by kind."""

    limit_bytes: int
    used: dict[str, int] = field(default_factory=dict)
    denied: int = 0

    @property
    def total(self) -> int:
        return sum(self.used.values())

    @property
    def remaining(self) -> int:
        return self.limit_bytes - self.total

    def fits(self, value: Any) -> bool:
        return size_of(value) <= self.remaining

    def charge(self, kind: str, value: Any) -> int:
        n = size_of(value)
        if n > self.remaining:
            self.denied += 1
            raise BudgetExceeded(f"{kind} needs {n} bytes but {self.remaining} remain", kind=kind, needed=n)
        self.used[kind] = self.used.get(kind, 0) + n
        return n
