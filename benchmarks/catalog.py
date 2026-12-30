"""SYNTHETIC tool catalogs for scalability experiments.

These are definitions only. No server stands behind them, and they are never presented as real MCP
integrations. Each catalog contains the real workbench tools plus generated distractors.
"""

from __future__ import annotations

import asyncio
import functools
import random
import tempfile
from pathlib import Path
from typing import Any

from mcp import Client

from skillflowiq.discovery import tool_definition
from skillflowiq.workbench import build_server

SYSTEMS = ["crm", "billing", "calendar", "mail", "chat", "wiki", "tickets", "deploy", "monitoring", "storage", "warehouse",
           "payments", "payroll", "inventory", "shipping", "analytics", "survey", "identity", "dns", "cdn", "queue", "search",
           "video", "translation", "maps", "weather", "contracts", "procurement", "helpdesk", "forms", "signing", "backup",
           "secrets", "featureflags", "experiments", "catalog", "loyalty", "fraud", "tax", "compliance"]
VERBS = [("list", "List"), ("get", "Fetch one"), ("create", "Create a new"), ("update", "Change an existing"),
         ("delete", "Permanently remove a"), ("search", "Search for a"), ("export", "Export"), ("archive", "Archive a")]
NOUNS = ["record", "account", "report", "file", "message", "invoice", "event", "user", "comment", "template", "policy",
         "job", "dataset", "column", "summary", "checksum", "document", "group", "alert", "session"]
PARAMS = {
    "id": {"type": "string", "description": "Unique identifier"},
    "limit": {"type": "integer", "description": "Maximum number of results", "default": 50, "maximum": 500},
    "cursor": {"type": "string", "description": "Pagination cursor from the previous response"},
    "filter": {"type": "string", "description": "Filter expression, for example status = 'open'"},
    "fields": {"type": "array", "items": {"type": "string"}, "description": "Fields to include in the response"},
    "dry_run": {"type": "boolean", "description": "Validate the request without applying it", "default": False},
    "format": {"type": "string", "enum": ["json", "csv", "pdf"], "description": "Output format"}}


@functools.cache
def real_tools() -> tuple[dict[str, Any], ...]:
    async def load() -> tuple[dict[str, Any], ...]:
        with tempfile.TemporaryDirectory() as tmp:
            async with Client(build_server(Path(tmp), Path(tmp) / "o.db")) as client:
                tools = (await client.list_tools()).tools
        return tuple(tool_definition(f"workbench/{t.name}", t.description or "", t.input_schema) for t in tools)

    import threading
    box: list[Any] = []
    t = threading.Thread(target=lambda: box.append(asyncio.run(load())))  # works inside a running loop too
    t.start()
    t.join()
    return box[0]


def synthetic_catalog(n: int, seed: int = 11) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    combos = [(s, v, noun) for s in SYSTEMS for v in VERBS for noun in NOUNS]
    rng.shuffle(combos)
    out = list(real_tools())
    for system, (verb, phrase), noun in combos[: n - len(out)]:
        names = rng.sample(sorted(PARAMS), k=rng.randint(2, 5))
        article = "" if phrase in ("List", "Export") else " "
        plural = "s" if phrase in ("List", "Export") else ""
        out.append(tool_definition(
            f"{system}/{verb}_{noun}",
            f"{phrase} {noun}{plural} in the {system} system.{article}Requires the {system}:{verb} permission.",
            {"type": "object", "properties": {p: PARAMS[p] for p in names}, "required": names[:1]}))
    return out[:n]
