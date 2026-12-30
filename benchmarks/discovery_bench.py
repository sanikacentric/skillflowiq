"""Track 1, deterministic: context size, retrieval quality and search latency by catalog size.

Catalogs are SYNTHETIC around the 17 real workbench tools. Byte counts are measured on the exact
serialized definitions. Tokens are estimates (bytes / 4).
"""

from __future__ import annotations

import asyncio
import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any

from benchmarks.catalog import synthetic_catalog
from benchmarks.common import percentile, save
from skillflowiq.context import estimate_tokens, size_of
from skillflowiq.discovery import ToolIndex, tool_definition

SIZES = [17, 100, 500, 1000]

# Labelled queries. "direct" shares vocabulary with the definition; "paraphrase" was written to
# avoid it. The ranker was frozen before these were first scored.
QUERIES: dict[str, tuple[list[str], list[str]]] = {
    "list_files": (["list the files in a directory"], ["what is inside this folder", "enumerate everything under src"]),
    "read_text": (["read a text file"], ["show me what the notes say", "open the readme"]),
    "hash_file": (["compute the sha-256 checksum of a file"], ["fingerprint this binary", "integrity digest for the download"]),
    "count_lines": (["count lines of code in a repository"], ["how big is this codebase", "LOC per language"]),
    "python_symbols": (["count python functions and classes"], ["how many methods lack documentation", "structure of the py modules"]),
    "find_markers": (["find todo and fixme comments"], ["unfinished work left in the code", "locate technical debt notes"]),
    "csv_profile": (["profile a csv file and its columns"], ["which fields in this spreadsheet hold numbers", "schema of the table"]),
    "csv_aggregate": (["sum a csv column grouped by another column"], ["revenue per region", "subtotal for each category in the spreadsheet"]),
    "csv_total": (["grand total of a numeric csv column"], ["add everything up", "overall amount in the sheet"]),
    "csv_total_streaming": (["add up a csv column row by row for a large file"], ["sum a huge spreadsheet without loading it", "constant memory total"]),
    "describe_column": (["descriptive statistics mean median standard deviation"], ["how spread out are the values", "average and dispersion of amounts"]),
    "digest_batch": (["hash every file in a directory as a batch job"], ["fingerprint the whole archive in the background", "bulk integrity check"]),
    "write_report": (["write a markdown report file"], ["save the findings as a document", "produce a summary page"]),
    "publish_record": (["publish a record with an idempotency key"], ["post the result exactly one time", "announce it without repeats"]),
    "append_record": (["append a record to an outbox channel"], ["add another entry to the log", "submit this for review"]),
    "fire_and_forget": (["send a record to a channel with no lookup"], ["notify and do not wait", "push it out without tracking"]),
    "find_record": (["look up whether a record exists by reference"], ["did we already send this", "check for an earlier submission"]),
}


async def facade_definitions() -> list[dict[str, Any]]:
    from helpers import new_home, service
    from mcp import Client

    from skillflowiq.server import build_server
    with tempfile.TemporaryDirectory() as tmp:
        async with Client(build_server(service(new_home(Path(tmp))))) as c:
            return [tool_definition(t.name, t.description or "", t.input_schema) for t in (await c.list_tools()).tools]


def main() -> dict[str, Any]:
    facade = size_of(asyncio.run(facade_definitions()))
    rows, misses, examples = [], [], []
    for n in SIZES:
        defs = synthetic_catalog(n)
        tracemalloc.start()
        start = time.perf_counter()
        index = ToolIndex(defs)
        build_ms = (time.perf_counter() - start) * 1000
        memory = tracemalloc.get_traced_memory()[0]
        tracemalloc.stop()
        for style in (0, 1):
            pairs = [(q, f"workbench/{tool}") for tool, qs in QUERIES.items() for q in qs[style]]
            at = {1: 0, 5: 0, 10: 0}
            rr, lat, sizes, fallback = 0.0, [], [], 0
            for query, want in pairs:
                start = time.perf_counter()
                sel = index.select(query, 10)
                lat.append((time.perf_counter() - start) * 1e6)
                names = [h.name for h in sel.hits]
                fallback += sel.fallback is not None
                sizes.append(size_of(sel.definitions[:5]))
                for k in at:
                    at[k] += want in names[:k]
                rr += 1 / (names.index(want) + 1) if want in names else 0
                if n in (100, 1000):
                    examples.append({"catalog": n, "style": "direct" if style == 0 else "paraphrase", "query": query, "wanted": want,
                                     "via": sel.fallback or "bm25", "bytes": sizes[-1],
                                     "top": [{"name": h.name, "score": h.score} for h in sel.hits[:5]]})
                if n == 1000 and want not in names[:5]:
                    misses.append({"query": query, "wanted": want, "top": names[:3]})
            m = len(pairs)
            rows.append({
                "catalog": n, "queries": "direct" if style == 0 else "paraphrase", "n": m,
                "recall_at_1": round(at[1] / m, 3), "recall_at_5": round(at[5] / m, 3), "recall_at_10": round(at[10] / m, 3),
                "precision_at_5": round(at[5] / m / 5, 3), "mrr": round(rr / m, 3), "fallback_used": fallback,
                "search_p50_us": round(percentile(lat, .5)), "search_p95_us": round(percentile(lat, .95)),
                "index_build_ms": round(build_ms, 1), "index_memory_kib": round(memory / 1024),
                "full_catalog_bytes": index.full_catalog_bytes(), "top5_bytes_mean": round(sum(sizes) / m)})
    out = {"kind": "deterministic", "catalog": "synthetic distractors around 17 real tool definitions",
           "facade_bytes": facade, "facade_tokens_estimate": estimate_tokens(facade), "rows": rows, "misses_at_1000": misses, "examples": examples}
    save("discovery", out, rows)
    return out


if __name__ == "__main__":
    main()
