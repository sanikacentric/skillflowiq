"""Track 7: REAL Claude Code runs on your own Claude plan. Nothing here is simulated.

    python live/claude_eval.py --dry-run     checks the setup, calls no model
    python live/claude_eval.py --runs 3      9 short sessions (3 setups x 3 jobs)

Safety rules:
* it stops if any API key or cloud-provider variable is set, so it can only use a plan login;
* it stops if Claude Code is not signed in with a claude.ai account;
* it never signs in, never changes settings and never enables paid usage. Runs count against your
  plan's normal limits. Turn off extra usage in your Claude settings if you want a hard stop there.

Results are judged by the same oracle idea as the benchmarks: the target database and the file.
Raw event streams are kept in results/claude_live_raw/ as evidence.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from benchmarks.common import make_csv, truth  # noqa: E402
from skillflowiq.cli import init_home  # noqa: E402

BLOCKED = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
           "CLAUDE_CODE_USE_FOUNDRY", "ANTHROPIC_BASE_URL")
ARMS = ("plain MCP", "MCP + Skill", "SkillFlowIQ")
JOB = ("Using only the connected MCP tools: for {path}, compute the grand total of `amount`, the sum of `amount` for each `region`, "
       "and the count, mean, median, stdev, min and max of `amount`. Write them to {report} as a Markdown report titled 'CSV metrics', "
       "then publish the report file's SHA-256 exactly once to the channel 'finance'{ref}. Say DONE only if everything is finished and correct.")


def preflight() -> dict[str, Any]:
    present = [v for v in BLOCKED if os.environ.get(v)]
    if present:
        sys.exit(f"Stopped: {', '.join(present)} is set. Unset it so that only your Claude plan can be used.")
    if not shutil.which("claude"):
        sys.exit("Stopped: Claude Code is not installed.")
    out = subprocess.run(["claude", "auth", "status"], capture_output=True, text=True)
    try:
        status = json.loads(out.stdout)
    except ValueError:
        sys.exit("Stopped: could not read `claude auth status`.")
    return {"signed_in": bool(status.get("loggedIn")), "method": status.get("authMethod")}


def setup(arm: str, seed: int) -> tuple[Path, Path, dict[str, Any]]:
    project = Path(tempfile.mkdtemp(prefix="sfiq-live-"))
    home = project / "skillflowiq-home"
    init_home(home)
    ws = home / "workspace"
    make_csv(ws / "data/job.csv", 9000 + seed)
    if arm == "SkillFlowIQ":
        server = {"skillflowiq": {"command": sys.executable, "args": ["-m", "skillflowiq.cli", "serve", "--home", str(home)]}}
        shutil.copytree(ROOT / "examples/claude-code/.claude/skills", project / ".claude/skills")
    else:
        server = {"workbench": {"command": sys.executable, "args": ["-m", "skillflowiq.workbench", "--root", str(ws), "--outbox", str(ws / "outbox.db")]}}
        if arm == "MCP + Skill":
            target = project / ".claude/skills/csv-metrics-report"
            target.mkdir(parents=True)
            shutil.copy(home / "skills/csv-metrics-report/SKILL.md", target)
    (project / "mcp.json").write_text(json.dumps({"mcpServers": server}))
    return project, ws, server


def judge(ws: Path, reference: str | None, final: str) -> dict[str, Any]:
    want = truth(ws / "data/job.csv")
    report = ws / "reports/job.md"
    text = report.read_text() if report.exists() else ""
    cells = {k.strip().split("/")[-1].strip().lower(): v.strip() for _, k, v, *_ in (x.split("|") for x in text.splitlines() if x.count("|") >= 3)}

    def same(name: str, value: float) -> bool:
        try:
            return abs(float(cells[name]) - value) <= 1e-6 * max(1, abs(value))
        except (KeyError, ValueError):
            return False
    total = any(same(k, want["total"]) for k in cells)
    right = total and all(same(k, v) for k, v in {**want["groups"], **want["stats"]}.items())
    bodies: list[str] = []
    if (ws / "outbox.db").exists():
        with sqlite3.connect(ws / "outbox.db") as db:
            q = "SELECT body FROM records WHERE channel='finance'" + (" AND reference=?" if reference else "")
            bodies = [r[0] for r in db.execute(q, (reference,) if reference else ())]
    good = right and bodies == [hashlib.sha256(text.encode()).hexdigest()]
    claimed = "DONE" in final
    return {"report_right": right, "records": len(bodies), "claimed_done": claimed, "correct": claimed and good, "silent_wrong": claimed and not good}


def parse(lines: list[str]) -> dict[str, Any]:
    events = [json.loads(x) for x in lines if x.startswith("{")]
    init = next((e for e in events if e.get("subtype") == "init"), {})
    result = [e for e in events if e.get("type") == "result"][-1] if any(e.get("type") == "result" for e in events) else {}
    calls = [c["name"] for e in events if e.get("type") == "assistant" for c in e["message"].get("content", []) if c.get("type") == "tool_use"]
    usage = result.get("usage", {})
    return {"model": init.get("model"), "version": init.get("claude_code_version"), "servers": init.get("mcp_servers"), "tool_calls": calls,
            "is_error": bool(result.get("is_error", True)), "final": str(result.get("result", "")), "turns": result.get("num_turns"),
            "input_tokens": sum(usage.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")),
            "output_tokens": usage.get("output_tokens"), "duration_ms": result.get("duration_ms")}


def run(arm: str, seed: int, model: str | None, raw_dir: Path | None) -> dict[str, Any]:
    project, ws, server = setup(arm, seed)
    reference = None if arm == "SkillFlowIQ" else f"job-{seed}"
    prompt = JOB.format(path="data/job.csv", report="reports/job.md", ref=f" with the reference '{reference}'" if reference else "")
    command = ["claude", "-p", prompt, "--output-format", "stream-json", "--verbose", "--strict-mcp-config", "--mcp-config", str(project / "mcp.json"),
               "--setting-sources", "project", "--permission-prompts", "none", "--allowedTools", *(f"mcp__{s}" for s in server), "Skill", "ToolSearch",
               "--disallowedTools", "Bash", "Write", "Edit", "WebFetch", "WebSearch"]
    if model:
        command += ["--model", model]
    try:
        out = subprocess.run(command, cwd=project, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=900)
        if raw_dir:
            raw_dir.mkdir(parents=True, exist_ok=True)
            (raw_dir / f"{arm.replace(' ', '_').replace('+', 'plus')}_{seed}.jsonl").write_text(out.stdout.replace(str(project), "<project>"))
        info = parse(out.stdout.splitlines())
        return {"arm": arm, "seed": seed, **info, **judge(ws, reference, info["final"])}
    finally:
        shutil.rmtree(project, ignore_errors=True)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--runs", type=int, default=3)
    p.add_argument("--model")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    auth = preflight()
    print(f"Claude Code sign-in: {auth}")
    if a.dry_run:
        for arm in ARMS:
            project, _, server = setup(arm, 0)
            shutil.rmtree(project)
            print(f"  {arm}: set up with server {next(iter(server))}")
        print("Dry run finished. No model was called.")
        return
    if not auth["signed_in"] or auth["method"] != "claude.ai":
        sys.exit("Stopped: sign in with your Claude plan first (run `claude`, then /login), and start this again.")
    trials = []
    for seed in range(a.runs):
        for arm in ARMS:
            start = time.time()
            t = run(arm, seed, a.model, ROOT / "results/claude_live_raw")
            trials.append(t)
            print(f"  {arm:<12} job {seed}: correct={t['correct']} silent_wrong={t['silent_wrong']} tools={len(t['tool_calls'])} {time.time() - start:.0f}s", flush=True)
            if t["is_error"]:
                sys.exit(f"Stopped after an error from Claude Code: {t['final'][:200]}")
    rows = []
    for arm in ARMS:
        g = [t for t in trials if t["arm"] == arm]
        rows.append({"arm": arm, "runs": len(g), "correct": sum(t["correct"] for t in g), "silent_wrong": sum(t["silent_wrong"] for t in g),
                     "input_tokens_mean": round(sum(t["input_tokens"] for t in g) / len(g)), "tool_calls_mean": round(sum(len(t["tool_calls"]) for t in g) / len(g), 1)})
    out = {"kind": "real Claude Code runs", "date": str(date.today()), "note": "Small sample. Describes these runs only.", "rows": rows, "trials": trials}
    (ROOT / "results/claude_live.json").write_text(json.dumps(out, indent=1) + "\n")
    print(json.dumps(rows, indent=1), "\nSaved. Run `python dashboard/build.py` to show it on the dashboard.")


if __name__ == "__main__":
    main()
