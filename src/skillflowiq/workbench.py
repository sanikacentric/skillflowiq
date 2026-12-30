"""A small, real MCP server used by the demo Skills: files, code, CSV numbers and an outbox.

It has no knowledge of SkillFlowIQ. Run it with
`python -m skillflowiq.workbench --root DIR --outbox FILE`.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import csv
import hashlib
import json
import math
import re
import sqlite3
import statistics
import time
from collections import Counter
from pathlib import Path
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

_READ = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
_SKIP = {"node_modules", "__pycache__"}


def build_server(root: Path, outbox: Path) -> MCPServer:
    root = root.resolve()
    server = MCPServer("workbench", version="1.0.0", log_level="ERROR")

    def inside(raw: str) -> Path:
        path = (root / raw).resolve()
        if not path.is_relative_to(root):
            raise ToolError("path is outside the workbench root")
        return path

    def files(base: Path, suffixes: list[str] | None = None) -> list[Path]:
        return [p for p in sorted(base.rglob("*")) if p.is_file() and not p.is_symlink()
                and not any(x.startswith(".") or x in _SKIP for x in p.relative_to(base).parts)
                and (not suffixes or p.suffix in suffixes)]

    def read_column(path: str, name: str) -> list[float]:
        with inside(path).open(newline="", encoding="utf-8") as fh:
            return [float(row[name]) for row in csv.DictReader(fh)]

    def db() -> sqlite3.Connection:
        con = sqlite3.connect(outbox, timeout=15)
        con.execute("CREATE TABLE IF NOT EXISTS records(id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT,"
                    " reference TEXT, body TEXT, idem_key TEXT UNIQUE, created REAL)")
        return con

    @server.tool(annotations=_READ)
    def list_files(path: str = ".", suffixes: list[str] | None = None) -> dict[str, Any]:
        """List the files under a directory, optionally only those with the given suffixes."""
        base = inside(path)
        found = [p.relative_to(base).as_posix() for p in files(base, suffixes)]
        return {"count": len(found), "files": found[:500]}

    @server.tool(annotations=_READ)
    def read_text(path: str, max_bytes: int = 20000) -> dict[str, Any]:
        """Read a text file and return its content."""
        data = inside(path).read_bytes()
        return {"text": data[:max_bytes].decode("utf-8", "replace"), "truncated": len(data) > max_bytes}

    @server.tool(annotations=_READ)
    def hash_file(path: str) -> dict[str, Any]:
        """Compute the SHA-256 checksum of a file."""
        return {"sha256": hashlib.sha256(inside(path).read_bytes()).hexdigest()}

    @server.tool(annotations=_READ)
    def count_lines(path: str = ".", suffixes: list[str] | None = None) -> dict[str, Any]:
        """Count source files and lines of code in a repository directory, grouped by file suffix."""
        by: Counter[str] = Counter()
        chosen = files(inside(path), suffixes)
        for p in chosen:
            with p.open("rb") as fh:
                by[p.suffix or "(none)"] += sum(1 for _ in fh)
        return {"files": len(chosen), "lines": sum(by.values()), "by_suffix": dict(sorted(by.items()))}

    @server.tool(annotations=_READ)
    def python_symbols(path: str = ".") -> dict[str, Any]:
        """Parse Python source and count functions, classes and functions missing a docstring."""
        funcs = classes = undocumented = broken = 0
        for p in files(inside(path), [".py"]):
            try:
                tree = ast.parse(p.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError):
                broken += 1
                continue
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    funcs += 1
                    undocumented += ast.get_docstring(node) is None
                elif isinstance(node, ast.ClassDef):
                    classes += 1
        return {"functions": funcs, "classes": classes, "undocumented_functions": undocumented, "unparsable_files": broken}

    @server.tool(annotations=_READ)
    def find_markers(path: str = ".", markers: list[str] | None = None) -> dict[str, Any]:
        """Find TODO and FIXME comments left in source files."""
        rx = re.compile(r"\b(" + "|".join(re.escape(m) for m in markers or ["TODO", "FIXME"]) + r")\b")
        hits = [{"file": p.relative_to(root).as_posix(), "line": i}
                for p in files(inside(path)) for i, line in enumerate(p.read_text("utf-8", "replace").splitlines(), 1)
                if rx.search(line)]
        return {"count": len(hits), "locations": hits[:200]}

    @server.tool(annotations=_READ)
    def csv_profile(path: str) -> dict[str, Any]:
        """Profile a CSV file: row count, column names and which columns are numeric."""
        with inside(path).open(newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        columns = list(rows[0]) if rows else []

        def numeric(c: str) -> bool:
            try:
                return all(math.isfinite(float(r[c])) for r in rows)
            except (TypeError, ValueError):
                return False

        return {"rows": len(rows), "columns": columns, "numeric": [c for c in columns if numeric(c)]}

    @server.tool(annotations=_READ)
    def csv_aggregate(path: str, column: str, op: str, group_by: str | None = None) -> dict[str, Any]:
        """Aggregate a numeric CSV column with sum, mean, min, max or count, optionally grouped by another column."""
        fn = {"sum": math.fsum, "mean": statistics.fmean, "min": min, "max": max, "count": len}[op]
        groups: dict[str, list[float]] = {}
        with inside(path).open(newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                groups.setdefault(row[group_by] if group_by else "all", []).append(float(row[column]))
        return {"op": op, "groups": {k: fn(v) for k, v in sorted(groups.items())}}

    @server.tool(annotations=_READ)
    def csv_total(path: str, column: str) -> dict[str, Any]:
        """Add up one numeric CSV column over all rows and return the grand total."""
        values = read_column(path, column)
        return {"total": math.fsum(values), "rows": len(values)}

    @server.tool(annotations=_READ)
    def csv_total_streaming(path: str, column: str) -> dict[str, Any]:
        """Add up one numeric CSV column row by row, for files too large to load at once."""
        total = compensation = 0.0
        rows = 0
        with inside(path).open(newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):  # Kahan summation
                y = float(row[column]) - compensation
                t = total + y
                compensation, total, rows = (t - total) - y, t, rows + 1
        return {"total": total, "rows": rows}

    @server.tool(annotations=_READ)
    def describe_column(path: str, column: str) -> dict[str, Any]:
        """Descriptive statistics for a numeric CSV column: mean, median, standard deviation, min and max."""
        v = read_column(path, column)
        return {"count": len(v), "mean": statistics.fmean(v), "median": statistics.median(v),
                "stdev": statistics.stdev(v) if len(v) > 1 else 0.0, "min": min(v), "max": max(v)}

    @server.tool(annotations=_READ)
    async def digest_batch(path: str, suffixes: list[str] | None = None, delay_ms: int = 0) -> dict[str, Any]:
        """Hash every file in a directory as one long-running batch job and return a combined digest."""
        combined, chosen = hashlib.sha256(), files(inside(path), suffixes)
        for p in chosen:
            combined.update(hashlib.sha256(p.read_bytes()).digest())
            await asyncio.sleep(delay_ms / 1000)
        return {"files": len(chosen), "digest": combined.hexdigest()}

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=True))
    def write_report(path: str, title: str, facts: dict[str, Any]) -> dict[str, Any]:
        """Write a Markdown report file with a title and a table of named facts."""
        target = inside(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        lines = [f"# {title}", "", "| Fact | Value |", "| --- | --- |"]
        for name, value in facts.items():
            for sub, v in (value.items() if isinstance(value, dict) else [("", value)]):
                lines.append(f"| {name}{' / ' + sub if sub else ''} | {v if isinstance(v, str) else json.dumps(v)} |")
        data = ("\n".join(lines) + "\n").encode()
        temp = target.with_name(target.name + ".tmp")
        temp.write_bytes(data)
        temp.replace(target)
        return {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}

    def insert(channel: str, reference: str, body: str, key: str | None) -> dict[str, Any]:
        with db() as con:
            if key and (row := con.execute("SELECT id FROM records WHERE idem_key=?", (key,)).fetchone()):
                return {"record_id": row[0], "channel": channel}
            cur = con.execute("INSERT INTO records(channel,reference,body,idem_key,created) VALUES(?,?,?,?,?)",
                              (channel, reference, body, key, time.time()))
            return {"record_id": cur.lastrowid, "channel": channel}

    post = ToolAnnotations(read_only_hint=False, destructive_hint=False)

    @server.tool(annotations=post)
    def publish_record(channel: str, reference: str, body: str, idempotency_key: str | None = None) -> dict[str, Any]:
        """Publish a record to an outbox channel. Repeating the same idempotency key has no further effect."""
        return insert(channel, reference, body, idempotency_key)

    @server.tool(annotations=post)
    def append_record(channel: str, reference: str, body: str) -> dict[str, Any]:
        """Append a record to an outbox channel. Every call adds a new record."""
        return insert(channel, reference, body, None)

    @server.tool(annotations=post)
    def fire_and_forget(channel: str, reference: str, body: str) -> dict[str, Any]:
        """Send a record to a channel that offers no lookup and no de-duplication."""
        return insert(channel, reference, body, None)

    @server.tool(annotations=_READ)
    def find_record(channel: str, reference: str) -> dict[str, Any]:
        """Look up whether a record with this reference exists in an outbox channel."""
        with db() as con:
            row = con.execute("SELECT id FROM records WHERE channel=? AND reference=?", (channel, reference)).fetchone()
        return {"found": row is not None, "record": {"record_id": row[0], "channel": channel} if row else None}

    return server


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--outbox", type=Path, required=True)
    opts = parser.parse_args()
    build_server(opts.root, opts.outbox).run("stdio")


if __name__ == "__main__":
    main()
