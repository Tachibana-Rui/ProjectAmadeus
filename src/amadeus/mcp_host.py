"""An explicit, isolated MCP client per configured server and operation.

No tool is auto-run and no implicit conversation is sent. A bounded short-lived
connection prevents session/cache state from crossing authenticated callers.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import secrets
import sqlite3
import time
from typing import Any
from uuid import uuid4

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from amadeus.config import Settings
from amadeus.contracts import Principal
from amadeus.mcp_policy import ServerConfig, canonical, digest, minimal_environment, reject_sensitive
from amadeus.mcp_transport import LimitedHTTPTransport, bounded_stdio


class MCPHost:
    def __init__(self, settings: Settings):
        self.settings = settings
        path = settings.path(settings.external_servers_file)
        content = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"servers": []}
        if set(content) != {"servers"}:
            raise ValueError("MCP configuration must contain only servers")
        configs = [ServerConfig.model_validate(item) for item in content["servers"]]
        if len(configs) > 16 or len({item.name for item in configs}) != len(configs):
            raise ValueError("MCP servers must have unique names and at most 16 entries")
        self.servers = {item.name: item for item in configs if item.enabled}
        self._semaphores = {
            name: asyncio.Semaphore(item.max_concurrency) for name, item in self.servers.items()
        }
        self._approvals: dict[str, dict[str, Any]] = {}
        self._closed = False
        audit = settings.path(settings.runtime_dir) / "mcp_audit.sqlite3"
        audit.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(audit, check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS events(trace_id TEXT PRIMARY KEY, tenant TEXT, user_id TEXT, task_id TEXT, payload TEXT)"
        )
        cutoff = (datetime.now(timezone.utc) - timedelta(days=settings.retention_days)).isoformat()
        self._db.execute("DELETE FROM events WHERE json_extract(payload, '$.timestamp') < ?", (cutoff,))
        self._db.commit()

    def _authorize(self, principal: Principal, server: str, scope: str, task_id: str | None) -> ServerConfig:
        principal.require(scope, task_id)
        if self._closed:
            raise RuntimeError("MCP host is closed")
        config = self.servers.get(server)
        if config is None:
            raise PermissionError("MCP server is not enabled")
        checks = [
            (principal.tenant_id, config.allowed_tenants),
            (principal.user_id, config.allowed_users),
            (principal.agent_id, config.allowed_agents),
        ]
        if any(value not in allowed for value, allowed in checks):
            raise PermissionError("Caller is not authorized for this MCP server")
        if config.allowed_tasks is not None and task_id not in config.allowed_tasks:
            raise PermissionError("MCP server is not authorized for this task")
        return config

    def _audit(
        self,
        principal: Principal,
        server: str,
        operation: str,
        target: str,
        task_id: str | None,
        arguments: Any,
        status: str,
        output: Any = None,
    ) -> str:
        trace_id = str(uuid4())
        value = {
            "trace_id": trace_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "tenant_id": principal.tenant_id,
            "user_id": principal.user_id,
            "agent_id": principal.agent_id,
            "task_id": task_id,
            "server": server,
            "operation": operation,
            "target": target,
            "input_sha256": digest(arguments),
            "output_sha256": digest(output),
            "authorization": "allowed" if status == "ok" else "failed_or_denied",
            "status": status,
        }
        self._db.execute(
            "INSERT INTO events VALUES(?,?,?,?,?)",
            (trace_id, principal.tenant_id, principal.user_id, task_id, json.dumps(value)),
        )
        self._db.commit()
        return trace_id

    async def get_trace(self, principal: Principal, trace_id: str) -> dict[str, Any]:
        row = self._db.execute(
            "SELECT task_id,payload FROM events WHERE trace_id=? AND tenant=? AND user_id=?",
            (trace_id, principal.tenant_id, principal.user_id),
        ).fetchone()
        if not row:
            raise KeyError("MCP trace not found")
        principal.require("trace:read", row[0])
        value = json.loads(row[1])
        if value["agent_id"] != principal.agent_id and not ({"admin", "*"} & principal.scopes):
            raise PermissionError("MCP trace belongs to another agent")
        return value

    @asynccontextmanager
    async def _client(self, config: ServerConfig):
        async with self._semaphores[config.name]:
            async with asyncio.timeout(config.timeout_seconds):
                if config.transport == "stdio":
                    transport = bounded_stdio(
                        config.command or "",
                        config.args,
                        str(self.settings.path(config.cwd)) if config.cwd else str(self.settings.root),
                        minimal_environment(config.env),
                        config.max_response_bytes,
                        self.settings.max_request_bytes,
                    )
                    async with Client(
                        transport, read_timeout_seconds=config.timeout_seconds, cache=None
                    ) as client:
                        yield client
                else:
                    headers = {}
                    if config.token_file:
                        key = self.settings.path(config.token_file).read_text(encoding="utf-8-sig").strip()
                        headers["Authorization"] = f"Bearer {key}"
                    async with httpx2.AsyncClient(
                        headers=headers,
                        timeout=config.timeout_seconds,
                        follow_redirects=False,
                        transport=LimitedHTTPTransport(config.max_response_bytes),
                    ) as http:
                        async with Client(
                            streamable_http_client(config.url or "", http_client=http),
                            read_timeout_seconds=config.timeout_seconds,
                            cache=None,
                        ) as client:
                            yield client

    def _bounded(self, config: ServerConfig, result: Any) -> dict[str, Any]:
        value = result.model_dump(mode="json", by_alias=True, exclude_none=True)
        if len(canonical(value)) > config.max_response_bytes:
            raise ValueError("External MCP response exceeds the configured limit")
        reject_sensitive(value)
        return value

    async def discover(self, principal: Principal) -> dict[str, Any]:
        # Task-bound callers discover within their own task, not another identity.
        if principal.task_ids is not None and not principal.task_ids:
            raise PermissionError("No tasks are authorized")
        initial_task = sorted(principal.task_ids)[0] if principal.task_ids else None
        principal.require("tools:read", initial_task)

        async def one(name: str) -> dict[str, Any]:
            try:
                registered = self.servers[name]
                candidates = (
                    set(principal.task_ids)
                    if principal.task_ids is not None
                    else set(registered.allowed_tasks or [])
                )
                if registered.allowed_tasks is not None:
                    candidates &= set(registered.allowed_tasks)
                if not candidates and (
                    principal.task_ids is not None or registered.allowed_tasks is not None
                ):
                    raise PermissionError("No shared task is authorized for discovery")
                task_id = sorted(candidates)[0] if candidates else None
                config = self._authorize(principal, name, "tools:read", task_id)
            except PermissionError:
                return {"server": name, "status": "not_authorized"}
            try:
                async with self._client(config) as client:
                    capabilities = client.server_capabilities
                    result: dict[str, Any] = {
                        "server": name,
                        "status": "ok",
                        "trust": "untrusted_external_data",
                        "protocol_version": client.protocol_version,
                        "tools": [],
                        "resources": [],
                        "prompts": [],
                    }
                    if capabilities.tools:
                        listing = self._bounded(config, await client.list_tools())
                        result["tools"] = [
                            dict(item, name=f"{name}::{item['name']}")
                            for item in listing["tools"]
                            if item["name"] in config.allowed_tools
                        ]
                    if capabilities.resources:
                        listing = self._bounded(config, await client.list_resources())
                        result["resources"] = [
                            item for item in listing["resources"] if item["uri"] in config.allowed_resources
                        ]
                    if capabilities.prompts:
                        listing = self._bounded(config, await client.list_prompts())
                        result["prompts"] = [
                            dict(item, name=f"{name}::{item['name']}")
                            for item in listing["prompts"]
                            if item["name"] in config.allowed_prompts
                        ]
                    result["trace_id"] = self._audit(
                        principal, name, "discover", "capabilities", task_id, {}, "ok", result
                    )
                    return result
            except asyncio.CancelledError:
                raise
            except Exception as error:
                trace = self._audit(
                    principal, name, "discover", "capabilities", task_id, {}, type(error).__name__
                )
                return {
                    "server": name,
                    "status": "unavailable",
                    "error_type": type(error).__name__,
                    "trace_id": trace,
                }

        return {
            "servers": await asyncio.gather(*(one(name) for name in self.servers)),
            "implicit_context_forwarding": False,
        }

    def _binding(
        self, principal: Principal, server: str, tool: str, arguments: dict[str, Any], task_id: str
    ) -> str:
        return digest(
            [principal.tenant_id, principal.user_id, principal.agent_id, server, tool, arguments, task_id]
        )

    async def approve(
        self,
        principal: Principal,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        task_id: str,
        caller_agent: str | None = None,
    ) -> dict[str, Any]:
        """Trusted control-plane only; this method is deliberately NOT an MCP tool."""
        principal.require("admin", task_id)
        target = principal.model_copy(update={"agent_id": caller_agent}) if caller_agent else principal
        config = self._authorize(target, server, "tools:call", task_id)
        if tool not in config.allowed_tools:
            raise PermissionError("Tool is not allowed")
        reject_sensitive(arguments)
        now = time.monotonic()
        self._approvals = {key: value for key, value in self._approvals.items() if value["expires"] > now}
        if len(self._approvals) >= 1000:
            raise ValueError("Too many outstanding approvals")
        token = secrets.token_urlsafe(32)
        self._approvals[token] = {
            "binding": self._binding(target, server, tool, arguments, task_id),
            "expires": now + 300,
        }
        trace = self._audit(
            principal,
            server,
            "approve",
            tool,
            task_id,
            {"caller_agent": target.agent_id, "arguments": arguments},
            "ok",
        )
        return {
            "approval": token,
            "expires_in_seconds": 300,
            "single_use": True,
            "caller_agent": target.agent_id,
            "tool": f"{server}::{tool}",
            "arguments_sha256": digest(arguments),
            "trace_id": trace,
        }

    async def call(
        self,
        principal: Principal,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        task_id: str,
        approval: str | None = None,
    ) -> dict[str, Any]:
        try:
            config = self._authorize(principal, server, "tools:call", task_id)
            if "::" in tool:
                namespace, tool = tool.split("::", 1)
                if namespace != server:
                    raise PermissionError("Tool namespace mismatch")
            if tool not in config.allowed_tools:
                raise PermissionError("Tool is not allowed")
            reject_sensitive(arguments)
            if len(canonical(arguments)) > self.settings.max_request_bytes:
                raise ValueError("Tool arguments exceed the configured limit")
            if tool not in config.read_only_tools:
                record = self._approvals.pop(approval, None) if isinstance(approval, str) else None
                if (
                    not record
                    or record["expires"] < time.monotonic()
                    or record["binding"] != self._binding(principal, server, tool, arguments, task_id)
                ):
                    raise PermissionError("A trusted, parameter-bound, single-use human approval is required")
            async with self._client(config) as client:
                result = self._bounded(config, await client.call_tool(tool, arguments))
            trace = self._audit(
                principal,
                server,
                "call",
                tool,
                task_id,
                arguments,
                "tool_error" if result.get("isError") else "ok",
                result,
            )
            return {
                "server": server,
                "tool": f"{server}::{tool}",
                "task_id": task_id,
                "trust": "untrusted_external_data",
                "result": result,
                "trace_id": trace,
            }
        except asyncio.CancelledError:
            self._audit(principal, server, "call", tool, task_id, arguments, "cancelled")
            raise
        except Exception as error:
            trace = self._audit(principal, server, "call", tool, task_id, arguments, type(error).__name__)
            if isinstance(error, (PermissionError, ValueError)):
                raise
            raise RuntimeError(
                f"External MCP call failed ({type(error).__name__}); trace_id={trace}"
            ) from None

    async def _read(
        self,
        principal: Principal,
        server: str,
        name: str,
        task_id: str,
        arguments: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        operation = "resource" if arguments is None else "prompt"
        try:
            config = self._authorize(principal, server, "tools:read", task_id)
            allowed = config.allowed_resources if arguments is None else config.allowed_prompts
            if name not in allowed:
                raise PermissionError(f"External {operation} is not allowed")
            reject_sensitive(arguments or {})
            if len(canonical(arguments or {})) > self.settings.max_request_bytes:
                raise ValueError("Prompt arguments exceed the configured limit")
            async with self._client(config) as client:
                value = (
                    await client.read_resource(name)
                    if arguments is None
                    else await client.get_prompt(name, arguments)
                )
                result = self._bounded(config, value)
            trace = self._audit(principal, server, operation, name, task_id, arguments, "ok", result)
            return {
                "server": server,
                "task_id": task_id,
                "trust": "untrusted_external_data",
                "result": result,
                "trace_id": trace,
            }
        except asyncio.CancelledError:
            self._audit(principal, server, operation, name, task_id, arguments, "cancelled")
            raise
        except Exception as error:
            trace = self._audit(principal, server, operation, name, task_id, arguments, type(error).__name__)
            if isinstance(error, (PermissionError, ValueError)):
                raise
            raise RuntimeError(
                f"External MCP {operation} failed ({type(error).__name__}); trace_id={trace}"
            ) from None

    async def read_resource(
        self, principal: Principal, server: str, uri: str, task_id: str
    ) -> dict[str, Any]:
        return await self._read(principal, server, uri, task_id)

    async def get_prompt(
        self, principal: Principal, server: str, name: str, arguments: dict[str, str], task_id: str
    ) -> dict[str, Any]:
        if "::" in name:
            namespace, name = name.split("::", 1)
            if namespace != server:
                raise PermissionError("Prompt namespace mismatch")
        return await self._read(principal, server, name, task_id, arguments)

    async def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._approvals.clear()
            self._db.close()
