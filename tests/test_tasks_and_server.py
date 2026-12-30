"""Wire-level tests of the MCP server, the official Skills extension and our Tasks extension."""

import asyncio
import json

import pytest
from helpers import CSV, REPO, outbox, service
from mcp import Client
from mcp.extensions.skills.client import SkillsClientExtension
from mcp.shared.exceptions import MCPError

from skillflowiq.server import build_server
from skillflowiq.tasks_ext import (
    EXTENSION_ID, UPDATE_TASK, CreateTaskResult, TasksClientExtension, UpdateParams, cancel, poll_once)

RUN = {"skill": "csv-metrics-report", "inputs": CSV}


async def accept(key, params):
    assert params["mode"] == "form" and "append_record" in params["message"]
    return {"action": "accept", "content": {"approve": True}}


async def decline(key, params):
    return {"action": "decline"}


async def test_capability_negotiation(home):
    async with Client(build_server(service(home))) as c:
        assert c.protocol_version == "2026-07-28"
        assert {EXTENSION_ID, "io.modelcontextprotocol/skills"} <= set(c.server_capabilities.extensions)


async def test_client_without_the_extension_gets_a_plain_result(home):
    async with Client(build_server(service(home))) as c:
        r = await c.call_tool("run_skill", RUN)
    assert r.structured_content["status"] == "completed" and r.structured_content["receipt"]["verified"]


async def test_client_with_the_extension_gets_a_task(home):
    ids = []
    ext = TasksClientExtension(on_task=ids.append, poll_s=0.02)
    async with Client(build_server(service(home)), extensions=[ext]) as c:
        r = await c.call_tool("run_skill", RUN)
        state = await poll_once(c, ids[0])
    assert r.structured_content["status"] == "completed" and not r.is_error
    assert state.status == "completed" and state.result["structuredContent"]["receipt"]["verified"]


async def test_approval_travels_as_a_standard_elicitation(home):
    ext = TasksClientExtension(on_input=accept, poll_s=0.02)
    async with Client(build_server(service(home)), extensions=[ext]) as c:
        r = await c.call_tool("run_skill", {"skill": "repo-health-report", "inputs": REPO})
    assert r.structured_content["status"] == "completed" and "input_required" in ext.seen and len(outbox(home)) == 1


async def test_declined_approval_has_no_effect(home):
    ext = TasksClientExtension(on_input=decline, poll_s=0.02)
    async with Client(build_server(service(home)), extensions=[ext]) as c:
        r = await c.call_tool("run_skill", {"skill": "repo-health-report", "inputs": REPO})
    # per the specification this is a completed task holding an error result, not a failed task
    assert r.is_error and ext.seen[-1] == "completed" and outbox(home) == []


async def test_unknown_task_and_unknown_input_keys(home):
    async with Client(build_server(service(home)), extensions=[TasksClientExtension()]) as c:
        with pytest.raises(MCPError):
            await poll_once(c, "nope")
        created = await c.session.call_tool("run_skill", {"skill": "repo-health-report", "inputs": REPO}, allow_claimed=True)
        assert isinstance(created, CreateTaskResult)
        while (await poll_once(c, created.task_id)).status == "working":
            await asyncio.sleep(0.02)
        await c.request(UPDATE_TASK, UpdateParams(task_id=created.task_id, input_responses={"bogus": {"action": "accept", "content": {"approve": True}}}))
        assert (await poll_once(c, created.task_id)).status == "input_required"
    assert outbox(home) == []


async def test_cancel_a_running_task(home):
    async with Client(build_server(service(home)), extensions=[TasksClientExtension()]) as c:
        created = await c.session.call_tool("run_skill", {"skill": "batch-digest", "inputs": {"path": ".", "channel": "c", "delay_ms": 2000}}, allow_claimed=True)
        await asyncio.sleep(0.2)
        await cancel(c, created.task_id)
        async with asyncio.timeout(5):
            while (state := await poll_once(c, created.task_id)).status == "working":
                await asyncio.sleep(0.05)
    assert state.status == "cancelled" and outbox(home) == []


async def test_task_survives_a_server_restart(home):
    inputs = {"path": ".", "channel": "c", "delay_ms": 100}
    async with Client(build_server(service(home)), extensions=[TasksClientExtension()]) as c:
        created = await c.session.call_tool("run_skill", {"skill": "batch-digest", "inputs": inputs}, allow_claimed=True)
        await asyncio.sleep(0.1)
    async with Client(build_server(service(home)), extensions=[TasksClientExtension()]) as c:  # a new server
        async with asyncio.timeout(15):
            while (state := await poll_once(c, created.task_id)).status == "working":
                await asyncio.sleep(0.05)
    assert state.status == "completed" and not state.result["isError"] and len(outbox(home)) == 1


async def test_skills_are_served_through_the_official_extension(home):
    async with Client(build_server(service(home)), extensions=[SkillsClientExtension()]) as c:
        skills = c.extension(SkillsClientExtension)
        listed = await skills.list_skills()
        assert {s.frontmatter["name"] for s in listed.skills} == {"batch-digest", "csv-metrics-report", "repo-health-report"}
        entry = next(s for s in listed.skills if s.frontmatter["name"] == "csv-metrics-report")
        assert "# CSV metrics report" in (await skills.read_file(entry, "SKILL.md")).text


async def test_discovery_and_direct_calls(home):
    async with Client(build_server(service(home))) as c:
        found = (await c.call_tool("find_tools", {"query": "count lines of code", "limit": 2})).structured_content["tools"]
        assert found[0]["name"] == "workbench/count_lines" and len(found) <= 2
        ok = await c.call_tool("call_tool", {"tool": "workbench/csv_profile", "arguments": {"path": "data/sales.csv"}})
        assert ok.structured_content["untrusted_output"]["rows"] == 240
        for tool in ("workbench/publish_record", "workbench/append_record", "workbench/fire_and_forget", "x/y"):
            r = await c.call_tool("call_tool", {"tool": tool, "arguments": {"channel": "c", "reference": "r", "body": "b"}})
            assert r.is_error
    assert outbox(home) == []


async def test_guided_run_catches_a_skipped_step_then_accepts_the_fix(home):
    async with Client(build_server(service(home))) as c:
        async def step(sid, args):
            return await c.call_tool("guided_step", {"run_id": run, "step_id": sid, "arguments": args})

        started = (await c.call_tool("start_guided_run", RUN)).structured_content
        run, data = started["run_id"], {"path": CSV["path"]}
        await step("profile", data)
        total = (await step("total", {**data, "column": "amount"})).structured_content["untrusted_output"]
        groups = (await step("groups", {**data, "column": "amount", "op": "sum", "group_by": "region"})).structured_content["untrusted_output"]
        # `stats` is skipped and its numbers are made up
        made_up = {"count": 240, "mean": 1.0, "median": 1.0, "stdev": 1.0, "min": 1.0, "max": 1.0}
        facts = {"Total": total["total"], "Sum": groups["groups"], "Statistics": made_up}
        await step("report", {"path": CSV["report"], "title": "CSV metrics", "facts": facts})
        report = await step("publish", {"channel": "finance", "reference": run, "body": "x"})
        assert report.is_error and "not released" in report.content[0].text and outbox(home) == []
        finish = (await c.call_tool("finish_guided_run", {"run_id": run})).structured_content
        assert finish["status"] == "running" and any(p["id"] == "mandatory:stats" for p in finish["problems"])

        facts["Statistics"] = (await step("stats", {**data, "column": "amount"})).structured_content["untrusted_output"]
        sha = (await step("report", {"path": CSV["report"], "title": "CSV metrics", "facts": facts})).structured_content["untrusted_output"]["sha256"]
        await step("publish", {"channel": "finance", "reference": run, "body": sha})
        assert (await c.call_tool("finish_guided_run", {"run_id": run})).structured_content["status"] == "completed"
    assert len(outbox(home)) == 1


async def test_errors_are_structured(home):
    async with Client(build_server(service(home))) as c:
        r = await c.call_tool("run_skill", {"skill": "nope", "inputs": {}})
    assert r.is_error and json.loads(r.content[0].text.split(": ", 1)[-1] if not r.content[0].text.startswith("{") else r.content[0].text)["code"] == "dependency"
