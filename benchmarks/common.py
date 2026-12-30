"""Helpers shared by every benchmark track."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import random
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
RESULTS = ROOT / "results"


def wilson(k: int, n: int) -> list[float]:
    """95% Wilson score interval, in percent."""
    if n == 0:
        return [0.0, 0.0]
    z, p = 1.96, k / n
    mid, half = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return [max(0.0, round(100 * (mid - half) / (1 + z * z / n), 1)), round(100 * (mid + half) / (1 + z * z / n), 1)]


def draw(*parts: object) -> float:
    """A uniform number fixed by its label, so every architecture meets the same bad luck."""
    h = hashlib.sha256("|".join(map(str, parts)).encode()).digest()
    return int.from_bytes(h[:8], "big") / 2**64


def percentile(values: list[float], q: float) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, round(q * (len(s) - 1)))]


def make_csv(path: Path, seed: int, rows: int = 60) -> None:
    rng = random.Random(seed)
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "region", "amount"])
        for i in range(rows):
            w.writerow([i, rng.choice(["north", "south", "east", "west"]), f"{rng.uniform(5, 900):.2f}"])


def truth(path: Path) -> dict[str, Any]:
    """Ground truth for the oracle: written separately from both the tools and the verifier."""
    with path.open(newline="") as fh:
        data = [(r["region"], Fraction(r["amount"])) for r in csv.DictReader(fh)]
    v = sorted(a for _, a in data)
    n, mean = len(v), sum(v, Fraction(0)) / len(v)
    groups: dict[str, Fraction] = {}
    for region, a in data:
        groups[region] = groups.get(region, Fraction(0)) + a
    return {
        "total": float(sum(v)), "groups": {k: float(x) for k, x in groups.items()},
        "stats": {"count": n, "mean": float(mean), "median": float((v[(n - 1) // 2] + v[n // 2]) / 2),
                  "stdev": math.sqrt(sum((x - mean) ** 2 for x in v) / (n - 1)), "min": float(v[0]), "max": float(v[-1])}}


def save(name: str, data: Any, rows: list[dict[str, Any]] | None = None) -> None:
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / f"{name}.json").write_text(json.dumps(data, indent=1) + "\n")
    if rows:
        with (RESULTS / f"{name}.csv").open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows({k: json.dumps(v) if isinstance(v, (list, dict)) else v for k, v in r.items()} for r in rows)
