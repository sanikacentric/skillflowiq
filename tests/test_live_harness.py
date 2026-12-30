"""The live harness is tested without calling a model."""

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("claude_eval", Path(__file__).parents[1] / "live/claude_eval.py")
live = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live)


@pytest.mark.parametrize("name", live.BLOCKED)
def test_refuses_anything_that_could_bill_an_api_account(monkeypatch, name):
    for v in live.BLOCKED:
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv(name, "x")
    with pytest.raises(SystemExit, match="Stopped"):
        live.preflight()


def test_parser_reads_a_stream_and_treats_a_missing_result_as_an_error():
    lines = [json.dumps(x) for x in (
        {"type": "system", "subtype": "init", "model": "m", "claude_code_version": "v", "mcp_servers": []},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "t1"}]}},
        {"type": "result", "is_error": False, "result": "DONE", "usage": {"input_tokens": 1, "cache_read_input_tokens": 2, "output_tokens": 3}})]
    out = live.parse(["noise", *lines])
    assert (out["tool_calls"], out["input_tokens"], out["is_error"]) == (["t1"], 3, False)
    assert live.parse(lines[:1])["is_error"]


def test_judge_accepts_correct_work_and_rejects_everything_else():
    from mcp import Client

    from skillflowiq.workbench import build_server
    _, ws, _ = live.setup("plain MCP", 1)

    async def work():
        async with Client(build_server(ws, ws / "outbox.db")) as c:
            async def call(name, **a):
                return (await c.call_tool(name, a)).structured_content
            total = await call("csv_total", path="data/job.csv", column="amount")
            groups = await call("csv_aggregate", path="data/job.csv", column="amount", op="sum", group_by="region")
            stats = await call("describe_column", path="data/job.csv", column="amount")
            rep = await call("write_report", path="reports/job.md", title="CSV metrics", facts={"Total": total["total"], "Sum": groups["groups"], "Statistics": stats})
            await call("publish_record", channel="finance", reference="job-1", body=rep["sha256"])
            good = live.judge(ws, "job-1", "DONE")
            await call("append_record", channel="finance", reference="job-1", body=rep["sha256"])
            return good, live.judge(ws, "job-1", "DONE"), live.judge(ws, "job-1", "could not finish")
    good, twice, unclaimed = asyncio.run(work())
    assert good["correct"] and twice["silent_wrong"] and not unclaimed["silent_wrong"] and not unclaimed["correct"]
