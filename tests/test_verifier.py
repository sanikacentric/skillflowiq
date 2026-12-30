"""The verifier must accept good runs, reject every tampered one, and stay independent."""

import ast
import json
import sqlite3
from pathlib import Path

import pytest
from helpers import CSV, edit, service

import skillflowiq.verifier as verifier_module


def test_verifier_imports_nothing_from_the_project():
    tree = ast.parse(Path(verifier_module.__file__).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and not (node.module or "").startswith("skillflowiq")
        if isinstance(node, ast.Import):
            assert not any(a.name.startswith("skillflowiq") for a in node.names)


async def good_run(home):
    async with service(home) as svc:
        out = await svc.engine.execute(svc.engine.create_run("csv-metrics-report", CSV))
        assert out["status"] == "completed", out
        return out["run_id"]


async def recheck(home):
    svc = service(home)
    run_id = svc.store.runs()[0]["run_id"]
    report = await svc.engine.verify(run_id)
    return report["passed"], {c["id"] for c in report["checks"] if c["status"] != "pass"}


def sql(home, statement, *params):
    with sqlite3.connect(home / ".state/state.db") as db:
        assert db.execute(statement, params).rowcount > 0


async def test_accepts_a_good_run(home):
    await good_run(home)
    assert await recheck(home) == (True, set())


async def test_runs_in_a_separate_process(home):
    import os
    await good_run(home)
    svc = service(home, verify="process")
    report = await svc.engine.verify(svc.store.runs()[0]["run_id"])
    assert report["passed"] and report["verifier_pid"] != os.getpid()


@pytest.mark.parametrize("statement,expected", [
    ("UPDATE events SET payload_json=replace(payload_json,'true','false') WHERE type='policy.decision'", "audit_chain"),
    ("DELETE FROM events WHERE type='policy.decision' AND step_id='stats'", "audit_chain"),
    ("DELETE FROM events WHERE n > 12", "evidence:publish"),
    ("DELETE FROM evidence WHERE digest=(SELECT output_ref FROM steps WHERE step_id='stats')", "evidence:stats"),
    ("UPDATE evidence SET body=replace(body,'\"rows\":240','\"rows\":999') WHERE body LIKE '%\"total\"%'", "evidence:total"),
    ("UPDATE steps SET status='pending' WHERE step_id='stats'", "mandatory:stats"),
    ("UPDATE steps SET args_json='{}' WHERE step_id='groups'", "binding:groups"),
    ("UPDATE steps SET tool='workbench/read_text' WHERE step_id='groups'", "binding:groups"),
    ("UPDATE runs SET inputs_json=replace(inputs_json,'finance','payroll')", "audit_chain"),
    ("UPDATE runs SET contract_json=replace(contract_json,'\"checks\":[','\"checks\":[ ')", "audit_chain"),
])
async def test_rejects_tampered_state(home, statement, expected):
    await good_run(home)
    sql(home, statement)
    passed, failed = await recheck(home)
    assert not passed and expected in failed


async def test_rejects_edited_artifact(home):
    await good_run(home)
    edit(home / "workspace/reports/s.md", "Total |", "Total  |")
    passed, failed = await recheck(home)
    assert not passed and "report_intact" in failed


async def test_rejects_a_duplicate_or_missing_effect(home):
    await good_run(home)
    with sqlite3.connect(home / "workspace/outbox.db") as db:
        db.execute("INSERT INTO records(channel,reference,body) SELECT channel,reference,body FROM records")
    assert (await recheck(home))[1] == {"published_once"}
    with sqlite3.connect(home / "workspace/outbox.db") as db:
        db.execute("DELETE FROM records WHERE id > 1")
        db.execute("UPDATE records SET body='something else'")
    assert (await recheck(home))[1] == {"published_once"}
    with sqlite3.connect(home / "workspace/outbox.db") as db:
        db.execute("DELETE FROM records")
    assert (await recheck(home))[1] == {"published_once"}


async def test_check_that_cannot_run_counts_as_failed(home):
    await good_run(home)
    (home / "workspace/data/sales.csv").unlink()
    passed, failed = await recheck(home)
    assert not passed and "total_correct" in failed


async def test_verifier_crash_fails_closed(home, monkeypatch):
    await good_run(home)
    svc = service(home, verify="process")
    monkeypatch.setattr("skillflowiq.runtime.sys.executable", "/bin/false")
    report = await svc.engine.verify(svc.store.runs()[0]["run_id"])
    assert not report["passed"]


async def test_verifier_opens_state_read_only(home):
    run_id = await good_run(home)
    svc = service(home)
    v = verifier_module.Verifier(str(svc.store.path), svc.store.key, run_id, [str(home / "workspace")])
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        v.db.execute("DELETE FROM runs")


async def test_receipt_is_signed(home):
    from skillflowiq.canonical import digest, mac
    run_id = await good_run(home)
    svc = service(home)
    receipt = json.loads(svc.store.run(run_id)["receipt_json"])
    signature = receipt.pop("signature")
    assert signature == mac(svc.store.key, digest(receipt))
