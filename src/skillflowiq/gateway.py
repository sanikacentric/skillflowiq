"""The only path to a tool. Connects to MCP servers with the official SDK and enforces policy."""

from __future__ import annotations

import asyncio
from typing import Any

from mcp import Client, StdioServerParameters
from mcp.shared.exceptions import MCPError

from .canonical import canonical, digest
from .discovery import ToolIndex, tool_definition
from .errors import ApprovalRequired, InvalidToolResponse, PolicyDenied, ToolError, ToolTimeout, TransientToolError
from .faults import FaultPlan
from .security import PolicyEngine, redact, scan_untrusted
from .store import GLOBAL, Store
from .telemetry import Telemetry


class _Connection:
    """Owns one MCP client. The SDK needs enter and exit in the same task, so each has its own."""

    def __init__(self, name: str, target: Any) -> None:
        self.name, self.target = name, target
        self.client: Client | None = None
        self._stop = asyncio.Event()
        self._ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._own(), name=f"mcp:{name}")

    async def _own(self) -> None:
        try:
            async with Client(self.target) as client:
                self.client = client
                self._ready.set_result(None)
                await self._stop.wait()
        except BaseException as exc:
            if not self._ready.done():
                self._ready.set_exception(
                    exc if isinstance(exc, Exception) else TransientToolError(f"{self.name}: connection cancelled"))
            elif isinstance(exc, asyncio.CancelledError):
                raise
        finally:
            self.client = None

    async def ready(self) -> Client:
        await asyncio.shield(self._ready)
        if self.client is None:
            raise TransientToolError(f"MCP server {self.name!r} is not connected")
        return self.client

    async def close(self) -> None:
        self._stop.set()
        await asyncio.wait([self._task], timeout=10)


class ToolGateway:
    """`targets` maps a server name to anything `mcp.Client` accepts. By default it comes from policy."""

    def __init__(self, policy: PolicyEngine, store: Store, telemetry: Telemetry,
                 targets: dict[str, Any] | None = None, faults: FaultPlan | None = None) -> None:
        self.policy, self.store, self.telemetry = policy, store, telemetry
        self.targets: dict[str, Any] = targets if targets is not None else {
            name: StdioServerParameters(command=s.command, args=s.args, env=s.env)
            for name, s in policy.policy.servers.items()}
        self.faults = faults or FaultPlan()
        self.definitions: dict[str, dict[str, Any]] = {}
        self.capabilities: dict[str, dict[str, Any]] = {}
        self.index = ToolIndex([])
        self.calls = 0
        self._conns: dict[str, _Connection] = {}

    async def __aenter__(self) -> "ToolGateway":
        for name in self.targets:
            await self._connect(name)
        self.reindex()
        return self

    async def __aexit__(self, *_: object) -> None:
        for conn in self._conns.values():
            await conn.close()

    async def _connect(self, name: str) -> Client:
        conn = self._conns[name] = _Connection(name, self.targets[name])
        client = await conn.ready()
        self.capabilities[name] = {
            "protocol": client.protocol_version,
            "extensions": sorted((client.server_capabilities.extensions or {}) if client.server_capabilities else [])}
        cursor = None
        while True:
            page = await client.list_tools(cursor=cursor)
            for tool in page.tools:
                full = f"{name}/{tool.name}"
                self.definitions[full] = tool_definition(full, tool.description or "", tool.input_schema)
                found = scan_untrusted(tool.description or "")
                if found:
                    self.store.event(GLOBAL, "security.suspicious_description", {"tool": full, "patterns": found})
            cursor = page.next_cursor
            if not cursor:
                return client

    def reindex(self) -> None:
        """Index only tools that policy allows, so a denied tool never costs context."""
        self.index = ToolIndex(d for n, d in self.definitions.items() if self.policy.rule(n).allow)

    def pins(self) -> dict[str, str]:
        return {n: digest(d) for n, d in sorted(self.definitions.items())}

    async def call(self, tool: str, args: dict[str, Any], *, run_id: str = GLOBAL, step_id: str = "",
                   scope: set[str] | None = None, approved: bool = False, idem_key: str | None = None,
                   timeout: float | None = None) -> dict[str, Any]:
        """Authorize, audit, then call. There is no other method that reaches a server."""
        decision = self.policy.decide(tool, args, scope=scope, definition=self.definitions.get(tool))
        if decision.allowed and tool not in self.definitions:
            decision = type(decision)(False, f"{tool} is not provided by any connected server", decision.rule)
        allowed = decision.allowed and (approved or not decision.needs_approval)
        self.store.event(run_id, "policy.decision", {
            "tool": tool, "allowed": allowed, "reason": decision.reason, "args_hash": digest(args)}, step_id)
        if not decision.allowed:
            raise PolicyDenied(decision.reason, tool=tool)
        if not allowed:
            raise ApprovalRequired(f"{tool} needs human approval", tool=tool)
        assert decision.rule is not None
        payload = dict(args)
        if idem_key and decision.rule.key_param:
            payload[decision.rule.key_param] = idem_key
        limit = timeout or decision.rule.timeout_s
        with self.telemetry.span("tool.call", tool=tool, run_id=run_id, step_id=step_id) as span:
            self.calls += 1
            self.faults.before_call(tool)
            output = await self._invoke(tool, payload, limit)
            output = self.faults.after_call(tool, output)
            found = scan_untrusted(canonical(output))
            if found:  # logged only: output is data and is never interpreted as instructions
                self.store.event(run_id, "security.suspicious_output", {"tool": tool, "patterns": found}, step_id)
            span.set_attribute("output_bytes", len(canonical(output)))
            return output

    async def _invoke(self, tool: str, args: dict[str, Any], limit: float) -> dict[str, Any]:
        server, name = tool.split("/", 1)
        try:
            client = await self._conns[server].ready()
        except (TransientToolError, KeyError):
            client = await self._connect(server)
        try:
            async with asyncio.timeout(limit):  # cancelling the await makes the SDK send notifications/cancelled
                result = await client.call_tool(name, args)
        except TimeoutError as exc:
            raise ToolTimeout(f"{tool} gave no answer within {limit}s", tool=tool) from exc
        except MCPError as exc:
            if "closed" in str(exc).lower() or self._conns[server].client is None:
                raise ToolTimeout(f"connection to {server} was lost during the call", tool=tool) from exc
            raise ToolError(f"{tool}: {redact(str(exc))}", tool=tool) from exc
        text = " ".join(getattr(c, "text", "") for c in result.content)
        if result.is_error:
            kind = TransientToolError if "transient:" in text else ToolError
            raise kind(f"{tool}: {redact(text)[:500]}", tool=tool)
        output = redact(result.structured_content)
        if not isinstance(output, dict):
            raise InvalidToolResponse(f"{tool} returned no structured content", tool=tool)
        try:
            canonical(output)
        except ValueError as exc:
            raise InvalidToolResponse(f"{tool} returned a non-finite number", tool=tool) from exc
        return output
