"""Build the static dashboard: `python dashboard/build.py` writes docs/index.html.

Everything on the page comes from results/*.json or from scenarios executed during this build.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))

from scenarios import ROOT, SCENARIOS, record  # noqa: E402


def load() -> dict[str, Any]:
    names = ("discovery", "crash", "verifier", "security", "overhead", "agent_sim", "context")
    data: dict[str, Any] = {n: json.loads((ROOT / "results" / f"{n}.json").read_text()) for n in names}
    data["crash"].pop("trials")
    data["runs"] = [asyncio.run(record(k)) for k in SCENARIOS]
    data["built"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    evidence = ROOT / "docs/evidence/claude-code-connection.json"
    data["claude"] = json.loads(evidence.read_text()) if evidence.exists() else None
    live = ROOT / "results/claude_live.json"
    data["claude_live"] = json.loads(live.read_text()) if live.exists() else None
    return data


def render(data: dict[str, Any], live_token: str = "") -> str:
    page = (Path(__file__).parent / "template.html").read_text()
    blob = json.dumps(data, separators=(",", ":")).replace("<", "\\u003c")
    return page.replace("__DATA__", blob).replace("__LIVE_TOKEN__", live_token)


if __name__ == "__main__":
    out = ROOT / "docs/index.html"
    out.write_text(render(load()))
    print(f"wrote {out} ({out.stat().st_size // 1024} KiB)")
