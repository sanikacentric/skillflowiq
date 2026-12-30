"""The MCP Tasks extension (`io.modelcontextprotocol/tasks`, specification 2026-07-28).

The Python SDK (2.4.1) does not ship this extension, so it is implemented here through the SDK's
public extension API. It is NOT an official SDK component. Not implemented: `notifications/tasks`
(optional in the specification; clients poll).

Mapping notes:
* A run that ends badly is a `completed` task whose tool result has `isError: true`. The
  specification reserves the `failed` status for JSON-RPC errors.
* A step waiting for approval is `input_required` with a standard elicitation, so the person sees
  the request in their own client.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timezone
from typing import Any, Literal

import anyio
from mcp import Client
from mcp.client.extension import ClaimContext, ClientExtension, ResultClaim
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.extension import Extension, MethodBinding
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolRequestParams, CallToolResult, RequestParams, Result, TextContent
from mcp import Method
from pydantic import Field

from .errors import SkillFlowError
from .service import Service

EXTENSION_ID = "io.modelcontextprotocol/tasks"
MODERN = frozenset({"2026-07-28"})
TTL_MS = 24 * 3600 * 1000
INVALID_PARAMS = -32602


class TaskIdParams(RequestParams):
    task_id: str


class UpdateParams(TaskIdParams):
    input_responses: dict[str, Any] = Field(default_factory=dict)


class TaskState(Result):
    result_type: Literal["complete"] = "complete"
    task_id: str
    status: Literal["working", "input_required", "completed", "failed", "cancelled"]
    status_message: str | None = None
    created_at: str
    last_updated_at: str
    ttl_ms: int | None
    poll_interval_ms: int | None = None
    input_requests: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


class Ack(Result):
    result_type: Literal["complete"] = "complete"


class CreateTaskResult(Result):
    result_type: Literal["task"] = "task"
    task_id: str
    status: str
    status_message: str | None = None
    created_at: str
    last_updated_at: str
    ttl_ms: int | None
    poll_interval_ms: int | None = None


GET_TASK = Method("tasks/get", TaskIdParams, TaskState, name_param="taskId")
UPDATE_TASK = Method("tasks/update", UpdateParams, Ack, name_param="taskId")
CANCEL_TASK = Method("tasks/cancel", TaskIdParams, Ack, name_param="taskId")


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def _declared(ctx: ServerRequestContext[Any, Any]) -> bool:
    caps = ctx.session.client_capabilities
    return bool(caps and caps.extensions and EXTENSION_ID in caps.extensions)


def tool_result(summary: dict[str, Any]) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(summary, ensure_ascii=False))],
                          structured_content=summary, is_error=summary["status"] != "completed")


class TasksExtension(Extension):
    identifier = EXTENSION_ID

    def __init__(self, service: Service, tool: str = "run_skill", poll_ms: int = 1000) -> None:
        self.service, self.tool, self.poll_ms = service, tool, poll_ms

    def methods(self) -> Sequence[MethodBinding]:
        return [GET_TASK.server_binding(self._get, protocol_versions=MODERN),
                UPDATE_TASK.server_binding(self._update, protocol_versions=MODERN),
                CANCEL_TASK.server_binding(self._cancel, protocol_versions=MODERN)]

    async def intercept_tool_call(self, params: CallToolRequestParams, ctx: ServerRequestContext[Any, Any],
                                  call_next: CallNext) -> HandlerResult:
        """Answer the run tool with a task, but only for a client that declared the extension."""
        if params.name != self.tool or not _declared(ctx):
            return await call_next(ctx)
        args = params.arguments or {}
        try:
            run_id = self.service.engine.create_run(str(args.get("skill", "")), dict(args.get("inputs") or {}))
        except SkillFlowError as exc:
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(exc.to_dict(), default=str))], is_error=True)
        task_id = self.service.store.create_task(run_id, TTL_MS)  # durable before it is returned
        self.service.launch(run_id)
        state = self._state(task_id, run_id)
        return CreateTaskResult(**{f: getattr(state, f) for f in CreateTaskResult.model_fields
                                   if f not in ("result_type", "meta")}).model_dump(by_alias=True, exclude_none=False, mode="json")

    def _run_id(self, task_id: str) -> str:
        task = self.service.store.task(task_id)
        if task is None:
            raise MCPError(code=INVALID_PARAMS, message="unknown task")
        return task["run_id"]

    def _state(self, task_id: str, run_id: str) -> TaskState:
        run, summary = self.service.store.run(run_id), self.service.engine.summary(run_id, compact=True)
        status, extra = run["status"], {}
        if status in ("pending", "running"):
            wire = "working"
        elif status == "waiting_approval":
            wire = "input_required"
            extra["input_requests"] = {f"approve:{a['step_id']}:{a['args_hash']}": {
                "method": "elicitation/create", "params": {
                    "mode": "form", "message": f"Allow this action? {a['summary']}",
                    "requestedSchema": {"type": "object", "required": ["approve"], "properties": {
                        "approve": {"type": "boolean", "title": "Approve exactly this action"}}}}}
                for a in summary["pending_approvals"]}
        elif status == "cancelled":
            wire = "cancelled"
        else:
            wire = "completed"
            extra["result"] = tool_result(summary).model_dump(by_alias=True, exclude_none=True, mode="json")
        done = sum(s == "succeeded" for s in summary["steps"].values())
        return TaskState(task_id=task_id, status=wire, status_message=f"{status}: {done}/{len(summary['steps'])} steps",
                         created_at=_iso(run["created"]), last_updated_at=_iso(run["updated"]), ttl_ms=TTL_MS,
                         poll_interval_ms=self.poll_ms, **extra)

    async def _get(self, ctx: ServerRequestContext[Any, Any], params: TaskIdParams) -> TaskState:
        run_id = self._run_id(params.task_id)
        if self.service.store.run(run_id)["status"] in ("pending", "running"):
            self.service.launch(run_id)  # no-op when alive; resumes the run after a server restart
        return self._state(params.task_id, run_id)

    async def _update(self, ctx: ServerRequestContext[Any, Any], params: UpdateParams) -> Ack:
        run_id = self._run_id(params.task_id)
        pending = {f"approve:{a['step_id']}:{a['args_hash']}": a for a in self.service.store.pending_approvals(run_id)}
        for key, response in params.input_responses.items():
            item = pending.get(key)
            if item is None or not isinstance(response, dict):
                continue  # the specification says to ignore unknown or answered keys
            approve = response.get("action") == "accept" and (response.get("content") or {}).get("approve") is True
            self.service.store.decide_approval(run_id, item["step_id"], item["args_hash"], approve, "mcp-elicitation")
        if pending and not self.service.store.pending_approvals(run_id):
            self.service.launch(run_id)
        return Ack()

    async def _cancel(self, ctx: ServerRequestContext[Any, Any], params: TaskIdParams) -> Ack:
        run_id = self._run_id(params.task_id)
        self.service.store.request_cancel(run_id, "mcp-client")
        if self.service.store.run(run_id)["status"] == "waiting_approval":
            self.service.launch(run_id)
        return Ack()


Elicit = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


class TasksClientExtension(ClientExtension):
    """Client half, used by the tests and the demo. Polls until the task is terminal."""

    identifier = EXTENSION_ID

    def __init__(self, on_input: Elicit | None = None, on_task: Callable[[str], None] | None = None,
                 poll_s: float | None = None) -> None:
        self.on_input, self.on_task, self.poll_s = on_input, on_task, poll_s
        self.seen: list[str] = []

    def claims(self) -> Sequence[ResultClaim[Any]]:
        return [ResultClaim(result_type="task", model=CreateTaskResult, resolve=self._resolve)]

    async def _resolve(self, created: CreateTaskResult, ctx: ClaimContext) -> CallToolResult:
        if self.on_task:
            self.on_task(created.task_id)
        answered: set[str] = set()
        while True:
            state = await ctx.session.request(GET_TASK, TaskIdParams(task_id=created.task_id))
            if not self.seen or self.seen[-1] != state.status:
                self.seen.append(state.status)
            if state.status == "completed":
                return CallToolResult.model_validate(state.result)
            if state.status in ("failed", "cancelled"):
                return CallToolResult(content=[TextContent(type="text", text=json.dumps(state.error or {"status": state.status}))], is_error=True)
            todo = {k: v for k, v in (state.input_requests or {}).items() if k not in answered}
            if todo:
                replies = {k: await self.on_input(k, v["params"]) if self.on_input else {"action": "decline"} for k, v in todo.items()}
                answered |= set(replies)
                await ctx.session.request(UPDATE_TASK, UpdateParams(task_id=created.task_id, input_responses=replies))
            await anyio.sleep(self.poll_s if self.poll_s is not None else (state.poll_interval_ms or 1000) / 1000)


async def poll_once(client: Client, task_id: str) -> TaskState:
    return await client.request(GET_TASK, TaskIdParams(task_id=task_id))


async def cancel(client: Client, task_id: str) -> None:
    await client.request(CANCEL_TASK, TaskIdParams(task_id=task_id))
