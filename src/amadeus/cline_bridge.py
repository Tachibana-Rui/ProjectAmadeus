"""Authenticated loopback Cline bridge and a narrow result-only stdio MCP.

This adapter never reads Cline account storage. Public extension exports cannot
cancel an agent; cancellation revokes the job result and stops waiting only.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
from pathlib import Path
import re
from typing import Any, Callable
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from .mcp_policy import reject_sensitive

MAX_CONFIG_BYTES = 16384
MAX_RESPONSE_BYTES = 131072
MAX_PROMPT_CHARS = 16000
MAX_RESULT_CHARS = 20000
JOB_ID = re.compile(r"^[a-f0-9]{32}$")


class ClineBridgeError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class ClineRunner:
    def __init__(
        self,
        workspace_root: str | Path,
        bridge_file: str | Path | None = None,
        timeout_seconds: float = 900,
        *,
        poll_seconds: float = 0.4,
    ):
        self.workspace_root = Path(workspace_root).resolve()
        self.bridge_file = Path(bridge_file) if bridge_file else self.workspace_root / "api/cline-bridge.json"
        if not self.workspace_root.is_dir() or not 0 < timeout_seconds <= 86400 or not 0 < poll_seconds <= 30:
            raise ClineBridgeError("cline_bridge_invalid_configuration")
        self.timeout_seconds, self.poll_seconds = timeout_seconds, poll_seconds
        self._closed = False
        self._jobs: dict[str, dict[str, str]] = {}

    def _connection(self) -> dict[str, str]:
        try:
            file = self.bridge_file.resolve(strict=True)
            if not file.is_relative_to(self.workspace_root) or file.stat().st_size > MAX_CONFIG_BYTES:
                raise ClineBridgeError("cline_bridge_invalid_configuration")
            config = json.loads(file.read_text(encoding="utf-8-sig"))
            url, token, workspace = config["url"], config["token"], config["workspace"]
            parsed = urlsplit(url)
            if (
                config.get("version") != 1
                or parsed.scheme != "http"
                or parsed.hostname != "127.0.0.1"
                or not parsed.port
                or parsed.username
                or parsed.password
                or parsed.path not in ("", "/")
                or parsed.query
                or parsed.fragment
                or not re.fullmatch(r"[a-f0-9]{64}", token)
                or os.path.normcase(str(Path(workspace).resolve()))
                != os.path.normcase(str(self.workspace_root))
            ):
                raise ClineBridgeError("cline_bridge_invalid_configuration")
            return {"url": url.rstrip("/"), "token": token}
        except ClineBridgeError:
            raise
        except FileNotFoundError:
            raise ClineBridgeError("cline_bridge_not_connected") from None
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            raise ClineBridgeError("cline_bridge_invalid_configuration") from None

    async def _request(
        self, connection: dict[str, str], method: str, route: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=5, trust_env=False, follow_redirects=False) as client:
                async with client.stream(
                    method,
                    connection["url"] + route,
                    headers={"Authorization": "Bearer " + connection["token"]},
                    json=payload,
                ) as response:
                    if response.status_code == 401:
                        raise ClineBridgeError("cline_bridge_authentication_failed")
                    if response.status_code == 409:
                        raise ClineBridgeError("cline_bridge_busy_or_job_closed")
                    if response.status_code >= 300:
                        raise ClineBridgeError("cline_bridge_request_failed")
                    output = bytearray()
                    async for chunk in response.aiter_bytes():
                        output.extend(chunk)
                        if len(output) > MAX_RESPONSE_BYTES:
                            raise ClineBridgeError("cline_bridge_response_too_large")
            result = json.loads(output)
            if not isinstance(result, dict):
                raise ClineBridgeError("cline_bridge_invalid_response")
            return result
        except ClineBridgeError:
            raise
        except httpx.HTTPError:
            raise ClineBridgeError("cline_bridge_unavailable") from None
        except (ValueError, TypeError):
            raise ClineBridgeError("cline_bridge_invalid_response") from None

    async def status(self) -> dict[str, Any]:
        if self._closed:
            return {
                "available": False,
                "connected": False,
                "cancel_supported": False,
                "reason": "cline_bridge_closed",
            }
        try:
            result = await self._request(self._connection(), "GET", "/status")
            if (
                result.get("connected") is not True
                or not isinstance(result.get("workspace"), str)
                or os.path.normcase(str(Path(result["workspace"]).resolve()))
                != os.path.normcase(str(self.workspace_root))
            ):
                raise ClineBridgeError("cline_bridge_invalid_response")
            # Never echo server-controlled configuration or credentials.
            return {
                key: result[key]
                for key in (
                    "available",
                    "connected",
                    "workspace",
                    "extension_version",
                    "cline_version",
                    "busy",
                    "active_job",
                    "cancel_supported",
                    "writable_enforced",
                )
                if key in result
            }
        except ClineBridgeError as error:
            return {"available": False, "connected": False, "cancel_supported": False, "reason": error.code}

    async def _cancel(self, connection: dict[str, str], job_id: str) -> None:
        try:
            await self._request(connection, "POST", f"/tasks/{job_id}/cancel", {})
        except ClineBridgeError:
            pass

    async def run(
        self,
        prompt: str,
        workspace: str | Path | None = None,
        writable: bool = True,
        on_event: Callable[[dict[str, Any]], Any] | None = None,
    ) -> dict[str, Any]:
        if (
            not isinstance(prompt, str)
            or not 1 <= len(prompt.strip()) <= MAX_PROMPT_CHARS
            or len(prompt) > MAX_PROMPT_CHARS
            or "\0" in prompt
            or type(writable) is not bool
        ):
            raise ClineBridgeError("cline_bridge_invalid_task")
        if self._closed:
            raise ClineBridgeError("cline_bridge_closed")
        try:
            reject_sensitive({"prompt": prompt})
        except ValueError:
            raise ClineBridgeError("cline_bridge_sensitive_input") from None
        if workspace is not None and os.path.normcase(str(Path(workspace).resolve())) != os.path.normcase(
            str(self.workspace_root)
        ):
            raise ClineBridgeError("cline_bridge_workspace_mismatch")
        connection, job_id = self._connection(), uuid4().hex
        if connection["token"] in prompt:
            raise ClineBridgeError("cline_bridge_sensitive_input")

        async def emit(state: str, **details: Any) -> None:
            if on_event:
                value = on_event(
                    {
                        "engine": "cline",
                        "job_id": job_id,
                        "status": state,
                        "label": "Cline 工作状态：" + state,
                        **details,
                    }
                )
                if inspect.isawaitable(value):
                    await value

        async def execute():
            last_state = None
            await self._request(
                connection,
                "POST",
                "/tasks",
                {
                    "job_id": job_id,
                    "prompt": prompt,
                    "workspace": str(self.workspace_root),
                    "writable": writable,
                },
            )
            while True:
                job = await self._request(connection, "GET", f"/tasks/{job_id}")
                state = job.get("status")
                if state != last_state:
                    await emit(state or "unknown", cancel_supported=False)
                    last_state = state
                if state in {"completed", "failed", "cancelled"}:
                    result = job.get("result", "")
                    if not isinstance(result, str) or len(result) > MAX_RESULT_CHARS:
                        raise ClineBridgeError("cline_bridge_invalid_response")
                    try:
                        reject_sensitive(result)
                    except ValueError:
                        raise ClineBridgeError("cline_bridge_sensitive_output") from None
                    if connection["token"] in result:
                        raise ClineBridgeError("cline_bridge_sensitive_output")
                    return {
                        "engine": "cline",
                        "tool": "cline",
                        "trust": "untrusted_external_data",
                        "job_id": job_id,
                        "status": state,
                        "result": result,
                        "text": result,
                        "cancel_supported": False,
                        "writable_enforced": False,
                        **({"error": job["error"]} if job.get("error") else {}),
                    }
                await asyncio.sleep(self.poll_seconds)

        self._jobs[job_id] = connection
        try:
            return await asyncio.wait_for(execute(), self.timeout_seconds)
        except TimeoutError:
            await self._cancel(connection, job_id)
            await emit("timeout", cancel_supported=False, agent_may_continue=True)
            return {
                "engine": "cline",
                "job_id": job_id,
                "status": "timeout",
                "result": "",
                "cancel_supported": False,
                "agent_may_continue": True,
                "error": "cline_bridge_timeout",
            }
        except asyncio.CancelledError:
            await asyncio.shield(self._cancel(connection, job_id))
            raise
        except Exception:
            await self._cancel(connection, job_id)
            raise
        finally:
            self._jobs.pop(job_id, None)

    async def report(self, job_id: str, result: str) -> dict[str, Any]:
        if (
            not isinstance(job_id, str)
            or not JOB_ID.fullmatch(job_id)
            or not isinstance(result, str)
            or not 1 <= len(result) <= MAX_RESULT_CHARS
        ):
            raise ClineBridgeError("cline_bridge_invalid_report")
        connection = self._connection()
        try:
            reject_sensitive(result)
        except ValueError:
            raise ClineBridgeError("cline_bridge_sensitive_output") from None
        if connection["token"] in result:
            raise ClineBridgeError("cline_bridge_sensitive_output")
        return await self._request(connection, "PUT", f"/tasks/{job_id}/result", {"result": result})

    async def close(self) -> None:
        self._closed = True
        await asyncio.gather(
            *(self._cancel(connection, job_id) for job_id, connection in tuple(self._jobs.items()))
        )


def create_report_server(workspace_root: str | Path, bridge_file: str | Path | None = None):
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations

    runner = ClineRunner(workspace_root, bridge_file)
    server = MCPServer("Amadeus Cline result callback")

    @server.tool(
        name="amadeus_work_report",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
        ),
    )
    async def amadeus_work_report(job_id: str, result: str) -> dict[str, Any]:
        """As the final action for an assigned Amadeus job, submit its concise final result.

        Use exactly the job_id from that assignment. Report only that job; no
        credentials, unrelated chat history, private memories or reasoning.
        """
        return await runner.report(job_id, result)

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="Result-only Cline stdio MCP callback")
    parser.add_argument("--stdio", action="store_true", required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--bridge-file", type=Path)
    args = parser.parse_args()
    create_report_server(args.workspace, args.bridge_file).run(transport="stdio")


if __name__ == "__main__":
    main()
