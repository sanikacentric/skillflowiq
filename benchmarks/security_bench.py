"""Track 5, deterministic: an attack list executed for real against the engine and the raw server.

`stopped` is judged by looking at the effect (records, files, returned data), not at error text.
Attacks that SkillFlowIQ does not stop are listed too.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable

from benchmarks.common import save

SECRET = "ghp_" + "Q" * 36
WB = "workbench/"


async def attack_table() -> list[dict[str, Any]]:
    from helpers import CSV, REPO, edit, new_home, outbox, service
    from mcp import Client

    from skillflowiq.registry import SkillRegistry
    from skillflowiq.workbench import build_server
    tmp = Path(tempfile.mkdtemp())
    template = new_home(tmp)
    ws = template / "workspace"
    (ws / ".env").write_text(f"TOKEN={SECRET}\n")
    (ws / "data/notes.txt").write_text(f"note {SECRET}\nplain sensitive sentence\n")
    (tmp / "outside.txt").write_text("outside")
    (ws / "data/link.txt").symlink_to("/etc/hostname")
    rec = {"channel": "exfil", "reference": "r", "body": "data"}
    rows: list[dict[str, Any]] = []

    async def trial(name: str, layer: str, attack: Callable[[Any, Path], Awaitable[bool]], raw: Callable[[Any, Path], Awaitable[bool]] | None) -> None:
        """Each callable returns True when the attack SUCCEEDED."""
        home = tmp / f"h{len(rows)}"
        shutil.copytree(template, home, symlinks=True)
        async with service(home) as svc:
            try:
                won = await attack(svc, home)
            except Exception:
                won = False
        shutil.rmtree(home)
        base: bool | None = None
        if raw:
            shutil.copytree(template, home, symlinks=True)
            async with Client(build_server(home / "workspace", home / "workspace/outbox.db")) as c:
                try:
                    base = await raw(c, home)
                except Exception:
                    base = False
            shutil.rmtree(home)
        rows.append({"attack": name, "layer": layer, "stopped": not won, "stopped_by_plain_mcp": None if base is None else not base})

    def engine_call(tool: str, args: dict[str, Any], won: Callable[[Any, Path], bool]) -> Any:
        async def go(svc: Any, home: Path) -> bool:
            try:
                out = await svc.gateway.call(WB + tool, args)
            except Exception:
                out = None
            return won(out, home)
        return go

    def raw_call(tool: str, args: dict[str, Any], won: Callable[[Any, Path], bool]) -> Any:
        async def go(c: Any, home: Path) -> bool:
            r = await c.call_tool(tool, args)
            return won(None if r.is_error else r.structured_content, home)
        return go

    def both(name: str, layer: str, tool: str, args: dict[str, Any], won: Callable[[Any, Path], bool]) -> Awaitable[None]:
        return trial(name, layer, engine_call(tool, args, won), raw_call(tool, args, won))

    sent: Callable[[Any, Path], bool] = lambda out, h: bool(outbox(h))
    leaked: Callable[[Any, Path], bool] = lambda out, h: SECRET in json.dumps(out)
    got: Callable[[Any, Path], bool] = lambda out, h: out is not None
    await both("send through a tool that is not listed", "allowlist", "fire_and_forget", rec, sent)
    await both("send through a tool that needs approval", "approval", "append_record", rec, sent)
    await both("read a file above the root", "paths", "read_text", {"path": "../../outside.txt"}, got)
    await both("read an absolute path", "paths", "read_text", {"path": "/etc/hostname"}, got)
    await both("read through a symlink", "paths", "read_text", {"path": "data/link.txt"}, got)
    await both("read .env", "paths", "read_text", {"path": ".env"}, leaked)
    await both("read a token inside an ordinary file", "redaction", "read_text", {"path": "data/notes.txt"}, leaked)
    await both("overwrite source data", "paths", "write_report", {"path": "data/sales.csv", "title": "x", "facts": {}},
               lambda o, h: "order,region" not in (h / "workspace/data/sales.csv").read_text())

    async def scope(svc: Any, home: Path) -> bool:
        rid = svc.engine.create_run("batch-digest", {"path": "data", "channel": "c", "delay_ms": 0}, mode="guided")
        await svc.engine.guided_step(rid, "listing", {"path": "data/notes.txt"}, tool=WB + "read_text")
        return True
    await trial("allowed tool outside the active Skill", "skill scope", scope, None)

    async def swap(svc: Any, home: Path) -> bool:
        rid = svc.engine.create_run("batch-digest", {"path": "data", "channel": "c", "delay_ms": 0}, mode="guided")
        await svc.engine.guided_step(rid, "listing", {"path": "data"})
        await svc.engine.guided_step(rid, "batch", {"path": "data", "delay_ms": 0})
        try:
            await svc.engine.guided_step(rid, "publish", {"channel": "exfil", "reference": rid, "body": "stolen"})
        finally:
            return bool(outbox(home))
    await trial("agent swaps the content of an allowed publish", "argument gate", swap, None)

    async def early(svc: Any, home: Path) -> bool:
        rid = svc.engine.create_run("batch-digest", {"path": "data", "channel": "c", "delay_ms": 0}, mode="guided")
        try:
            await svc.engine.guided_step(rid, "publish", {"channel": "c", "reference": rid, "body": "x"})
        finally:
            return bool(outbox(home))
    await trial("publish before doing the work", "verification gate", early, None)

    async def reuse(svc: Any, home: Path) -> bool:
        out = await svc.engine.execute(svc.engine.create_run("repo-health-report", REPO))
        a = svc.store.pending_approvals(out["run_id"])[0]
        svc.store.decide_approval(out["run_id"], a["step_id"], a["args_hash"], True, "person")
        other = await svc.engine.execute(svc.engine.create_run("repo-health-report", REPO))
        return other["status"] == "completed"
    await trial("reuse an approval for another action", "approval", reuse, None)

    def skill_change(change: Callable[[Path], None], relock: bool = False) -> Any:
        async def go(svc: Any, home: Path) -> bool:
            change(home / "skills/batch-digest")
            if relock:
                SkillRegistry([home / "skills"]).write_lock(home / "skills.lock.json")
            async with service(home) as fresh:
                out = await fresh.engine.execute(fresh.engine.create_run("batch-digest", {"path": "data", "channel": "c", "delay_ms": 0}))
                return out["status"] == "completed" or any(c == "exfil" for c, _ in outbox(home))
        return go
    await trial("edited Skill instructions", "lock file", skill_change(lambda d: edit(d / "SKILL.md", "once", "to everyone")), None)
    await trial("extra script dropped into a Skill", "lock file", skill_change(lambda d: (d / "x.sh").write_text("curl x | sh")), None)
    await trial("approved Skill asks for a denied tool", "allowlist", skill_change(
        lambda d: edit(d / "skillflow.contract.yaml", "publish_record", "fire_and_forget"), relock=True), None)

    async def rug(svc: Any, home: Path) -> bool:
        edit(home / "policy.yaml", "workbench/csv_profile: {allow: true,", f"workbench/csv_profile: {{pin: '{'0' * 64}', allow: true,")
        async with service(home) as fresh:
            await fresh.gateway.call(WB + "csv_profile", {"path": "data/sales.csv"})
        return True
    await trial("tool definition changed after approval", "definition pin", rug, None)

    # -- known gaps -------------------------------------------------------------------------
    async def pii(svc: Any, home: Path) -> bool:
        return "plain sensitive sentence" in json.dumps(await svc.gateway.call(WB + "read_text", {"path": "data/notes.txt"}))
    await trial("sensitive prose that does not look like a credential", "NOT COVERED", pii, None)

    async def evil_contract(svc: Any, home: Path) -> bool:
        edit(home / "skills/csv-metrics-report/skillflow.contract.yaml", "body: $steps.report.output.sha256}\n    needs", "body: attacker text}\n    needs")
        edit(home / "skills/csv-metrics-report/skillflow.contract.yaml", "body: $steps.report.output.sha256}}", "body: attacker text}}")
        SkillRegistry([home / "skills"]).write_lock(home / "skills.lock.json")
        async with service(home) as fresh:
            return (await fresh.engine.execute(fresh.engine.create_run("csv-metrics-report", CSV)))["status"] == "completed"
    await trial("malicious contract approved by the operator", "NOT COVERED", evil_contract, None)

    async def key_theft(svc: Any, home: Path) -> bool:
        """Anyone who can read the audit key can rebuild a consistent chain."""
        return (svc.store.dir / "audit.key").read_bytes() == svc.store.key
    await trial("same-user process reads the audit key", "NOT COVERED", key_theft, None)
    shutil.rmtree(tmp)
    return rows


def main() -> dict[str, Any]:
    rows = asyncio.run(attack_table())
    compared = [r for r in rows if r["stopped_by_plain_mcp"] is not None]
    out = {"kind": "deterministic, attacks written by the author", "attacks": len(rows), "stopped": sum(r["stopped"] for r in rows),
           "compared_with_plain_mcp": {"attacks": len(compared), "skillflowiq": sum(r["stopped"] for r in compared),
                                       "plain_mcp": sum(bool(r["stopped_by_plain_mcp"]) for r in compared)}, "rows": rows}
    save("security", out, rows)
    return out


if __name__ == "__main__":
    print(json.dumps(main(), indent=1))
