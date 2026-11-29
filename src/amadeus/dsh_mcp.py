"""Persistent, identity-scoped DSH MCP delegation through the packaged Node bridge.

The existing server owns model routes and native credentials. Only explicit task
text, the host-bound thread identity and approved file policy cross this pipe.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import inspect
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any
from uuid import uuid4

from .coding_tools import CodexRunner, CodingToolError, ProgressCallback, executor_runtime_root
from .core.safety import redact
from .harness_boundary import package_modules, write_boundary
from .mcp_policy import minimal_environment, reject_sensitive


_THREAD_KEYS = frozenset({"tenantId", "userId", "agentId", "threadId"})
_NATIVE_ENV = ("DSH_HOME", "DSH_AGENTS_HOME", "DSH_MCP_PROFILE", "DSH_MCP_FALLBACK_PATCH",
               "DSH_MCP_PRIMARY_LABEL", "DSH_MCP_FALLBACK_LABEL", "DSH_MCP_FALLBACK_CODES")
# Explicit user-selectable DSH model routes. "auto" keeps the native headless
# profile policy (Coding Plan primary, DeepSeek account fallback). The forced
# routes disable the fallback so every sub-task uses the same provider instead
# of re-trying an exhausted Coding Plan on each DSH call.
DSH_ROUTES = ("auto", "deepseek-account", "coding-plan")
_ROUTE_LABELS = {
    "auto": ("volcengine/coding-plan", "deepseek-account"),
    "deepseek-account": ("deepseek-account", "deepseek-account"),
    "coding-plan": ("volcengine/coding-plan", "volcengine/coding-plan"),
}
_DEEPSEEK_ACCOUNT_PATCH = """\
# Trusted overlay written by Amadeus for the user-selected DSH route.
# It makes the DeepSeek account the default model and never falls back to the
# Coding Plan route. Do not put credentials in this file.
- id: credentials
  disabled: false
- id: authorization
  disabled: false
- id: deepseek-account
  disabled: false
- id: agent-default-model
  config:
    provider: deepseek-account
    model: deepseek-flash
"""
_LABELS = frozenset({"DSH 正在调用主模型。", "DSH 正在调用备用模型。", "DSH 正在切换备用模型。",
                     "DSH 正在处理任务。", "DSH 正在调用一项工具。", "DSH 已收到一项工具结果。",
                     "DSH 的一项工具执行失败。"})
# Verbatim DSH progress. The display layer renders the payload; this label is
# only the one-line status used by assistive technology and compact cards.
_PROGRESS_LABELS = {
    "thinking": "DSH 正在思考。", "tool_call": "DSH 正在调用工具。",
    "tool_result": "DSH 已收到工具结果。", "tool_error": "DSH 的一项工具执行失败。",
    "text": "DSH 正在输出回答。", "status": "DSH 正在推进任务。", "error": "DSH 报告执行错误。",
}
_TRANSCRIPT_KINDS = frozenset({*_PROGRESS_LABELS, "event"})
_MAX_TRANSCRIPT_ITEMS = 4000
_MAX_TRANSCRIPT_CHARS = 500_000
_MAX_TRANSCRIPT_ITEM_CHARS = 12_000
_ERRORS = {
    "TIMEOUT": "timeout", "REQUEST_TIMEOUT": "timeout", "CANCELLED": "cancelled",
    "QUOTA": "quota_exceeded", "ACCOUNT_QUOTA": "quota_exceeded", "RATE_LIMIT": "rate_limited",
    "MISSING_CREDENTIAL": "configuration_required", "INVALID_CREDENTIAL": "configuration_required",
    "ACCOUNT_SIGN_IN_REQUIRED": "configuration_required", "ARK_ACCESS_DENIED": "access_denied",
    "CATALOG_ERROR": "model_configuration_error", "UNKNOWN_MODEL": "model_configuration_error",
    "NO_ADAPTER": "model_configuration_error", "UNSUPPORTED_TOOLS": "model_configuration_error",
    "TOOL_ACTIVATION_FAILED": "tool_activation_failed", "SESSION_STORE_LOCKED": "session_store_locked",
    "SESSION_STORE_INVALID": "session_store_invalid", "SESSION_STORE_UNAVAILABLE": "session_store_invalid",
    "SESSION_STORE_WRITE_FAILED": "session_store_invalid", "SESSION_CWD_MISMATCH": "session_cwd_mismatch",
    "SESSION_SCOPE_MISMATCH": "session_scope_mismatch", "FRAME_LIMIT": "output_limit",
    "PROTOCOL_ERROR": "invalid_process_output", "SERVER_EXITED": "bridge_unavailable",
    "SERVER_DISCONNECTED": "bridge_unavailable", "SERVER_START_FAILED": "bridge_unavailable",
    "CANCEL_ACK_TIMEOUT": "bridge_unavailable", "BRIDGE_ERROR": "bridge_unavailable",
    "CLIENT_CLOSED": "bridge_unavailable", "NOT_INITIALIZED": "bridge_unavailable",
}
_ERROR_TEXT = {
    "timeout": "DSH 本次调用超时。", "cancelled": "DSH 本次调用已取消。",
    "quota_exceeded": "DSH 当前模型额度不可用。", "rate_limited": "DSH 模型服务正在限流。",
    "configuration_required": "DSH 原生模型凭据需要重新配置。", "access_denied": "DSH 模型访问权限不足。",
    "model_configuration_error": "DSH 原生模型配置暂不可用。", "tool_activation_failed": "DSH 工具初始化失败。",
    "session_store_locked": "DSH 会话存储正由另一个客户端使用。",
    "session_store_invalid": "DSH 会话存储暂不可用。", "session_cwd_mismatch": "DSH 该线程的工作目录已改变，请新建对话线程。",
    "session_scope_mismatch": "DSH 会话身份范围不匹配。", "agent_failed": "DSH 本次工具调用未成功返回。",
}


@dataclass
class _Pending:
    future: asyncio.Future
    generation: int
    callback: ProgressCallback | None = None


class DshMcpRunner(CodexRunner):
    """One multiplexed Node bridge; the Node client owns session/queue storage."""

    display_name = "DSH MCP"
    unavailable_code = "deepseek_harness_unavailable"
    transport = "dsh_mcp"

    def __init__(self, workspace_root: str | Path, *, harness_entry: str | Path | None = None,
                 node_executable: str | Path | None = None, bridge_path: str | Path | None = None,
                 server_path: str | Path | None = None, runtime_dir: str | Path | None = None,
                 session_store_path: str | Path | None = None, timeout_seconds: float = 900,
                 max_output_bytes: int = 1048576, process_exit_timeout_seconds: float = 5,
                 cancel_timeout_seconds: float = 30, initialize_timeout_seconds: float = 15,
                 route: str = "auto"):
        super().__init__(workspace_root, executable="", timeout_seconds=timeout_seconds,
                         max_output_bytes=max_output_bytes, process_exit_timeout_seconds=process_exit_timeout_seconds)
        if (not math.isfinite(cancel_timeout_seconds) or not 0.1 <= cancel_timeout_seconds <= 30
                or not math.isfinite(initialize_timeout_seconds) or not 0.1 <= initialize_timeout_seconds <= 60):
            raise ValueError("invalid_coding_tool_limits")
        self._desktop_default = harness_entry is None
        desktop = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "Programs/DeepSeek Harness"
        self._desktop_command = (desktop / "DeepSeek Harness.exe").resolve()
        self._desktop_archive = (desktop / "resources/app.asar").resolve()
        self.harness_entry = (Path(harness_entry).resolve() if harness_entry is not None
                              else self._desktop_archive / "dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js")
        self.modules = (self._desktop_archive / "dsh/node_modules" if self._desktop_default
                        else package_modules(self.harness_entry))
        native_home = Path(os.environ.get("DSH_HOME") or Path.home() / ".dsh").resolve()
        self.node_executable = str(node_executable) if node_executable else shutil.which("node.exe" if os.name == "nt" else "node")
        self.bridge_path = Path(bridge_path or Path(__file__).with_name("node") / "bridge.mjs").resolve()
        self._resources: dict[str, bytes] = {}
        try:
            for name in ("client.mjs", "bridge.mjs", "launcher.mjs"):
                source = self.bridge_path.with_name(name)
                if source.stat().st_size > 4 * 1024 * 1024:
                    raise OSError("invalid_resource_size")
                self._resources[name] = source.read_bytes()
        except OSError:
            self._resources.clear()
        self.server_path = Path(server_path or native_home / "mcp/dsh-mcp-server.mjs").resolve()
        self.runtime_dir = Path(runtime_dir or executor_runtime_root() / "dsh-mcp").resolve()
        self.session_store_path = Path(session_store_path or self.runtime_dir / "sessions.json").resolve()
        if route not in DSH_ROUTES:
            raise ValueError("invalid_dsh_route")
        self.route = route
        self.primary_label, self.fallback_label = _ROUTE_LABELS[route]
        self.fallback_enabled = route == "auto"
        self.route_patch: Path | None = None
        if route == "deepseek-account":
            route_dir = self.runtime_dir / "routes"
            route_dir.mkdir(parents=True, exist_ok=True)
            patch = route_dir / "deepseek-account.patch.yml"
            if not patch.is_file() or patch.read_text(encoding="utf-8") != _DEEPSEEK_ACCOUNT_PATCH:
                patch.write_text(_DEEPSEEK_ACCOUNT_PATCH, encoding="utf-8")
            self.route_patch = patch.resolve()
        self.cancel_timeout_seconds = cancel_timeout_seconds
        self.initialize_timeout_seconds = initialize_timeout_seconds
        self._start_lock, self._shutdown_lock, self._write_lock = asyncio.Lock(), asyncio.Lock(), asyncio.Lock()
        self._bridge: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._ready = False
        self._generation = 0
        self._pending: dict[str, _Pending] = {}
        self._transcripts: dict[str, list[dict[str, str]]] = {}
        self._transcript_chars: dict[str, int] = {}
        self._directories: dict[int, tempfile.TemporaryDirectory] = {}
        self._progress_tasks: set[asyncio.Task] = set()
        self._cleanup_tasks: set[asyncio.Task] = set()
        self._initializing: asyncio.Future | None = None

    def status(self) -> dict[str, Any]:
        node = self.node_executable
        if node:
            candidate = Path(node)
            node = str(candidate.resolve()) if candidate.is_file() else shutil.which(node)
        reason = None
        if not node or os.name == "nt" and Path(node).suffix.lower() != ".exe":
            reason = "node_not_found"
        elif len(self._resources) != 3:
            reason = "bridge_not_found"
        elif not self.server_path.is_file():
            reason = "server_not_found"
        elif self._desktop_default and (not self._desktop_command.is_file() or not self._desktop_archive.is_file()):
            reason = "desktop_runtime_not_found"
        elif not self._desktop_default and not self.harness_entry.is_file():
            reason = "cli_not_found"
        elif self.modules is None:
            reason = "boundary_adapter_unavailable"
        elif self.runtime_dir.is_relative_to(self.workspace_root) or self.session_store_path.is_relative_to(self.workspace_root):
            reason = "executor_runtime_conflict"
        elif (self.harness_entry.is_relative_to(self.workspace_root)
              or self.modules is not None and self.modules.is_relative_to(self.workspace_root)
              or self._desktop_default and self._desktop_command.is_relative_to(self.workspace_root)
              or self.server_path.is_relative_to(self.workspace_root)
              or node is not None and Path(node).resolve().is_relative_to(self.workspace_root)):
            reason = "executor_runtime_conflict"
        elif not self.workspace_root.is_dir():
            reason = "workspace_unavailable"
        elif os.name != "nt":
            reason = "windows_launcher_required"
        if self._closed:
            reason = "closed"
        return {"available": reason is None, "reason": reason, "executable": node,
                "workspace_root": str(self.workspace_root), "tool": "deepseek_harness", "transport": "dsh_mcp",
                "dispatch": "thread_session_mcp", "connected": bool(self._ready and self._bridge and self._bridge.returncode is None),
                "supported_modes": ["read-only", "workspace-write"] if reason is None else [],
                "permission_backend": "windows_acl_with_fs_boundary", "sandbox": "workspace-write",
                "file_access": {"reference_reads": "os-readable", "business_write_root": str(self.workspace_root),
                                "external_reference_write_grants": False,
                                "runtime_state_exception": "native configuration, sessions and per-task private temp"},
                "authentication": "not_checked", "configuration_checked": False,
                "credential_mode": "native_headless_profile", "session_persistence": True,
                "route": self.route, "route_label": self.primary_label,
                "fallback_enabled": self.fallback_enabled,
                "timeout_seconds": self.timeout_seconds, "request_timeout_seconds": self.timeout_seconds + 30,
                "completion_scope": "tool_call", "task_outcome": "unverified"}

    def _environment(self) -> dict[str, str]:
        env = minimal_environment({name: value for name in _NATIVE_ENV
                                   if (value := os.environ.get(name)) and not value.startswith("()")})
        env["DSH_MCP_PRIMARY_LABEL"] = self.primary_label
        env["DSH_MCP_FALLBACK_LABEL"] = self.fallback_label
        return env

    def _initialize_params(self, directory: Path, node: str) -> dict[str, Any]:
        modules = self.modules
        if modules is None:
            raise CodingToolError("boundary_adapter_unavailable")
        patches = {mode: str(write_boundary(directory / mode, modules, self.workspace_root,
                                            mode == "workspace-write")) for mode in ("read-only", "workspace-write")}
        server_env = {name: value for name in _NATIVE_ENV
                      if (value := os.environ.get(name)) and not value.startswith("()")}
        server_env["DSH_MCP_PRIMARY_LABEL"] = self.primary_label
        server_env["DSH_MCP_FALLBACK_LABEL"] = self.fallback_label
        launcher = {"directory": str(directory / "launcher"), "nodeExecutable": node,
                    "entryPath": str(directory / "node/launcher.mjs"),
                    "targetCommand": str(self._desktop_command) if self._desktop_default else node,
                    "targetArgs": (["--expose-internals", str(self.harness_entry)] if self._desktop_default
                                   else [str(self.harness_entry)]),
                    "boundaryPatches": patches, "rebaseFilesystemCwd": True}
        if self.route_patch is not None:
            launcher["routePatch"] = str(self.route_patch)
        return {"serverPath": str(self.server_path), "command": node, "serverCwd": str(self.workspace_root),
                "sessionStorePath": str(self.session_store_path), "env": server_env,
                "launcher": launcher}

    def _allocate(self, callback: ProgressCallback | None = None) -> tuple[str, asyncio.Future]:
        identifier = "dsh-" + uuid4().hex
        future = asyncio.get_running_loop().create_future()
        future.add_done_callback(lambda completed: None if completed.cancelled() else completed.exception())
        self._pending[identifier] = _Pending(future, self._generation, callback)
        self._transcripts[identifier] = []
        self._transcript_chars[identifier] = 0
        return identifier, future

    async def _send(self, identifier: str, method: str, params: dict[str, Any]) -> None:
        async with self._write_lock:
            process = self._bridge
            if process is None or process.returncode is not None or process.stdin is None:
                raise CodingToolError("bridge_unavailable")
            try:
                process.stdin.write((json.dumps({"id": identifier, "method": method, "params": params}, ensure_ascii=False) + "\n").encode())
                await process.stdin.drain()
            except (OSError, BrokenPipeError, ConnectionResetError):
                raise CodingToolError("bridge_unavailable") from None

    async def _ensure_bridge(self) -> asyncio.subprocess.Process:
        async with self._start_lock:
            if self._closed:
                raise CodingToolError(self.unavailable_code)
            if self._ready and self._bridge is not None and self._bridge.returncode is None:
                return self._bridge
            if self._bridge is not None:
                await self._shutdown(self._bridge, graceful=False)
            info = await asyncio.to_thread(self.status)
            if not info["available"]:
                raise CodingToolError(info.get("reason") or self.unavailable_code)
            self._initializing = asyncio.get_running_loop().create_future()
            try:
                self.runtime_dir.mkdir(parents=True, exist_ok=True)
                directory = tempfile.TemporaryDirectory(prefix="connection-", dir=self.runtime_dir, ignore_cleanup_errors=True)
                folder = Path(directory.name).resolve()
                if not folder.is_relative_to(self.runtime_dir):
                    directory.cleanup()
                    raise CodingToolError("executor_runtime_conflict")
                self._generation += 1
                generation = self._generation
                self._directories[generation] = directory
                private_node = folder / "node"
                private_node.mkdir()
                for name, content in self._resources.items():
                    (private_node / name).write_bytes(content)
                params = self._initialize_params(folder, info["executable"])
                if self._closed:
                    raise CodingToolError(self.unavailable_code)
                options: dict[str, Any] = ({"creationflags": subprocess.CREATE_NO_WINDOW}
                                           if os.name == "nt" else {"start_new_session": True})
                process = await asyncio.create_subprocess_exec(info["executable"], str(private_node / "bridge.mjs"),
                    cwd=str(self.workspace_root), env=self._environment(), stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, **options)
                self._bridge = process
                self._processes.add(process)
                if self._closed:
                    raise CodingToolError(self.unavailable_code)
                self._reader = asyncio.create_task(self._read(process, generation))
                identifier, future = self._allocate()
                await self._send(identifier, "initialize", params)
                try:
                    initialized = await asyncio.wait_for(asyncio.shield(future), self.initialize_timeout_seconds)
                finally:
                    self._forget(identifier)
                if not isinstance(initialized, dict) or initialized.get("serverInfo", {}).get("name") != "dsh-headless":
                    raise CodingToolError("invalid_process_output")
                if self._closed:
                    raise CodingToolError(self.unavailable_code)
                self._ready = True
                return process
            except BaseException as exc:
                if self._bridge is not None:
                    await asyncio.shield(self._shutdown(self._bridge, graceful=False))
                else:
                    temporary = self._directories.pop(self._generation, None)
                    if temporary is not None:
                        temporary.cleanup()
                if isinstance(exc, (asyncio.CancelledError, CodingToolError)):
                    raise
                raise CodingToolError("timeout" if isinstance(exc, TimeoutError) else "process_error") from None
            finally:
                if self._initializing is not None and not self._initializing.done():
                    self._initializing.set_result(None)

    async def _emit(self, callback: ProgressCallback, payload: dict[str, Any]) -> None:
        try:
            value = callback(payload)
            if inspect.isawaitable(value):
                await value
        except Exception:
            pass

    def _schedule_progress(self, callback: ProgressCallback, payload: dict[str, Any]) -> None:
        if len(self._progress_tasks) >= 128:
            return
        task = asyncio.create_task(self._emit(callback, payload))
        self._progress_tasks.add(task)
        task.add_done_callback(self._progress_tasks.discard)

    def _record_progress(self, identifier: str, kind: str, text: str) -> None:
        """Keep a bounded live transcript for runs that die before returning."""
        transcript = self._transcripts.get(identifier)
        if transcript is None or len(text.strip()) == 0:
            return
        total = self._transcript_chars.get(identifier, 0)
        if len(transcript) >= _MAX_TRANSCRIPT_ITEMS or total + len(text) > _MAX_TRANSCRIPT_CHARS:
            return
        transcript.append({"kind": kind, "text": text})
        self._transcript_chars[identifier] = total + len(text)

    async def _read(self, process: asyncio.subprocess.Process, generation: int) -> None:
        buffer = b""
        error = "bridge_unavailable"
        try:
            assert process.stdout is not None
            while chunk := await process.stdout.read(8192):
                buffer += chunk
                if len(buffer) > max(self.max_output_bytes, 1048576):
                    raise CodingToolError("output_limit")
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        message = json.loads(line.decode("utf-8"))
                    except (ValueError, UnicodeError, RecursionError):
                        raise CodingToolError("invalid_process_output") from None
                    if not isinstance(message, dict) or not isinstance(message.get("id"), str):
                        raise CodingToolError("invalid_process_output")
                    pending = self._pending.get(message["id"])
                    if pending is None or pending.generation != generation:
                        continue
                    if "event" in message:
                        # Progress frames are small and bounded by the server; they
                        # must not consume the final-result size budget.
                        event = message["event"]
                        if isinstance(event, dict) and event.get("type") == "tool" and pending.callback is not None:
                            kind, detail = event.get("kind"), event.get("text")
                            if (isinstance(kind, str) and kind in _PROGRESS_LABELS
                                    and isinstance(detail, str) and detail.strip()
                                    and len(detail) <= _MAX_TRANSCRIPT_ITEM_CHARS):
                                self._record_progress(message["id"], kind, detail)
                                self._schedule_progress(pending.callback, {
                                    "status": "running", "label": _PROGRESS_LABELS[kind],
                                    "kind": kind, "detail": redact(detail)})
                            else:
                                # Pre-change bridges only sent frozen status labels.
                                label = event.get("label")
                                if isinstance(label, str) and label in _LABELS:
                                    self._schedule_progress(pending.callback,
                                                            {"status": "running", "label": label})
                        continue
                    self._pending.pop(message["id"], None)
                    if pending.future.done():
                        continue
                    if "error" in message:
                        raw = message["error"].get("code") if isinstance(message["error"], dict) else None
                        pending.future.set_exception(CodingToolError(_ERRORS.get(raw if isinstance(raw, str) else "", "bridge_unavailable")))
                    elif "result" in message:
                        if len(line) > self.max_output_bytes:
                            pending.future.set_exception(CodingToolError("output_limit"))
                        else:
                            pending.future.set_result(message["result"])
                    else:
                        raise CodingToolError("invalid_process_output")
        except asyncio.CancelledError:
            raise
        except CodingToolError as exc:
            error = exc.code
        except Exception:
            error = "invalid_process_output"
        finally:
            if self._bridge is process:
                self._ready = False
            for identifier, pending in list(self._pending.items()):
                if pending.generation == generation:
                    self._pending.pop(identifier, None)
                    if not pending.future.done():
                        pending.future.set_exception(CodingToolError(error))
            if self._bridge is process and not self._closed:
                cleanup = asyncio.create_task(self._shutdown(process, graceful=False))
                self._cleanup_tasks.add(cleanup)
                cleanup.add_done_callback(self._cleanup_tasks.discard)
                cleanup.add_done_callback(lambda completed: None if completed.cancelled() else completed.exception())

    def _forget(self, identifier: str) -> None:
        pending = self._pending.pop(identifier, None)
        if pending is not None and not pending.future.done():
            pending.future.cancel()
        self._transcripts.pop(identifier, None)
        self._transcript_chars.pop(identifier, None)

    async def _cancel_run(self, process: asyncio.subprocess.Process, identifier: str, future: asyncio.Future) -> None:
        if future.done():
            return
        control, acknowledgement = self._allocate()
        try:
            async with asyncio.timeout(self.cancel_timeout_seconds):
                await self._send(control, "cancel", {"requestId": identifier})
                await asyncio.shield(acknowledgement)
                await asyncio.shield(future)
        except (TimeoutError, CodingToolError):
            await self._shutdown(process, graceful=False)
        finally:
            self._forget(control)

    async def run(self, prompt: str, workspace: str | Path | None = None, writable: bool = True,
                  on_event: ProgressCallback | None = None, *, thread: dict[str, str] | None = None) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 16000 or "\0" in prompt:
            raise CodingToolError("invalid_prompt")
        if type(writable) is not bool:
            raise CodingToolError("invalid_sandbox")
        if (not isinstance(thread, dict) or thread.keys() != _THREAD_KEYS
                or any(not isinstance(value, str) or not value.strip() or len(value) > 256
                       or any(ord(char) < 32 for char in value) for value in thread.values())):
            raise CodingToolError("invalid_thread")
        try:
            reject_sensitive(prompt)
        except ValueError:
            raise CodingToolError("sensitive_input") from None
        target = self._workspace(workspace)
        process = await self._ensure_bridge()
        identifier, future = self._allocate(on_event)
        try:
            params = {"tool": "run_task_json", "task": prompt, "cwd": str(target),
                "thread": dict(thread),
                "timeoutMs": int(self.timeout_seconds * 1000), "requestTimeoutMs": int(self.timeout_seconds * 1000) + 30000,
                "permissionMode": "workspace-write" if writable else "read-only", "approvalPolicy": "never",
                "fallback": self.fallback_enabled}
            await self._send(identifier, "run_task", params)
            # Node owns the server budget + 30s request margin + bounded cancel
            # acknowledgement. No old 180s idle timer truncates a valid MCP run.
            result = await asyncio.wait_for(asyncio.shield(future), self.timeout_seconds + 65)
            output = self._result(result, target, writable)
            if "transcript" not in output:
                # A run that returned no event stream (older server, crash before
                # the final frame) still keeps the progress observed on the wire.
                transcript = self._sanitize_transcript(self._transcripts.get(identifier, []), None)
                if transcript:
                    output["transcript"] = transcript
            return output
        except asyncio.CancelledError:
            cancellation = asyncio.create_task(self._cancel_run(process, identifier, future))
            while not cancellation.done():
                try:
                    await asyncio.shield(cancellation)
                except asyncio.CancelledError:
                    continue
            await asyncio.gather(cancellation, return_exceptions=True)
            raise
        except TimeoutError:
            await self._cancel_run(process, identifier, future)
            raise CodingToolError("timeout") from None
        except CodingToolError as exc:
            if exc.code in {"bridge_unavailable", "invalid_process_output", "output_limit", "process_error"}:
                # A valid JSON error can arrive before Node's asynchronous
                # session-store cleanup finishes. Let the healthy bridge close
                # and flush its owned lock; fatal reader paths still stop hard.
                healthy_error = (exc.code == "bridge_unavailable" and self._ready
                                 and self._reader is not None and not self._reader.done())
                await self._shutdown(process, graceful=healthy_error)
            raise
        finally:
            self._forget(identifier)

    @staticmethod
    def _sanitize_transcript(value: Any, session_id: str | None) -> list[dict[str, str]]:
        if not isinstance(value, list):
            return []
        items: list[dict[str, str]] = []
        total = 0
        for entry in value[:_MAX_TRANSCRIPT_ITEMS]:
            if not isinstance(entry, dict):
                continue
            kind, text = entry.get("kind"), entry.get("text")
            if kind not in _TRANSCRIPT_KINDS or not isinstance(text, str) or not text.strip():
                continue
            if len(text) > _MAX_TRANSCRIPT_ITEM_CHARS:
                text = text[:_MAX_TRANSCRIPT_ITEM_CHARS] + "\n…（已截断）"
            if session_id:
                text = text.replace(session_id, "[会话标识已隐藏]")
            text = redact(text)
            total += len(text)
            if total > _MAX_TRANSCRIPT_CHARS:
                break
            item = {"kind": kind, "text": text}
            tool = entry.get("tool")
            if isinstance(tool, str) and tool.strip():
                item["tool"] = "".join(char for char in tool if ord(char) >= 32)[:80]
            items.append(item)
        return items

    def _result(self, result: Any, target: Path, writable: bool) -> dict[str, Any]:
        if not isinstance(result, dict) or not isinstance(result.get("structuredContent"), dict):
            raise CodingToolError("incomplete_response")
        structured = result["structuredContent"]
        base = {"tool": "deepseek_harness", "transport": "dsh_mcp", "workspace": str(target),
                "sandbox": "workspace-write" if writable else "read-only", "completion_scope": "tool_call",
                "task_outcome": "unverified", "fallback_used": structured.get("fallback_used") is True,
                "trust": "untrusted_external_data"}
        route = structured.get("route")
        if isinstance(route, str) and route in {"volcengine/coding-plan", "deepseek-account"}:
            base["route"] = route
        session_id = structured.get("session_id")
        transcript = self._sanitize_transcript(structured.get("transcript"),
                                               session_id if isinstance(session_id, str) else None)
        extra = {"transcript": transcript} if transcript else {}
        raw_error = structured.get("error_code")
        if raw_error is not None and not isinstance(raw_error, str):
            raise CodingToolError("invalid_process_output")
        if (result.get("isError") is True or raw_error or structured.get("timed_out") is True
                or type(structured.get("exit_code")) is int and structured["exit_code"] != 0):
            code = "timeout" if structured.get("timed_out") is True else _ERRORS.get(raw_error or "", "agent_failed")
            return {**base, "status": code if code in {"timeout", "cancelled"} else "failed",
                    "error": code, "text": _ERROR_TEXT.get(code, "DSH 本次工具调用未成功返回。"), **extra}
        text = structured.get("text")
        if not isinstance(text, str) or not text.strip() or type(structured.get("exit_code")) is not int:
            raise CodingToolError("incomplete_response")
        try:
            reject_sensitive(text)
        except ValueError:
            raise CodingToolError("sensitive_output") from None
        if isinstance(session_id, str) and session_id:
            text = text.replace(session_id, "[会话标识已隐藏]")
        if not text.strip():
            raise CodingToolError("incomplete_response")
        return {**base, "status": "completed", "text": text[:16000], "truncated": len(text) > 16000, **extra}

    async def _shutdown(self, process: asyncio.subprocess.Process, *, graceful: bool) -> None:
        async with self._shutdown_lock:
            if process not in self._processes:
                return
            if graceful and process.returncode is None and self._bridge is process:
                identifier, future = self._allocate()
                try:
                    await self._send(identifier, "close", {})
                    await asyncio.wait_for(asyncio.shield(future), self.process_exit_timeout_seconds)
                    if process.stdin is not None:
                        process.stdin.close()
                    await asyncio.wait_for(process.wait(), self.process_exit_timeout_seconds)
                except (TimeoutError, CodingToolError, OSError):
                    pass
                finally:
                    self._forget(identifier)
            if process.returncode is None:
                await self._stop(process)
            else:
                await self._close_pipes(process)
            reader = self._reader if self._bridge is process else None
            if reader is not None and reader is not asyncio.current_task() and not reader.done():
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
            self._processes.discard(process)
            if self._bridge is process:
                self._bridge = None
                self._ready = False
                temporary = self._directories.pop(self._generation, None)
                if temporary is not None:
                    temporary.cleanup()

    async def close(self) -> None:
        self._closed = True
        if self._bridge is not None:
            await self._shutdown(self._bridge, graceful=True)
        if self._initializing is not None and not self._initializing.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._initializing), self.process_exit_timeout_seconds)
            except TimeoutError:
                pass
        if self._bridge is not None:
            await self._shutdown(self._bridge, graceful=False)
        for task in tuple(self._progress_tasks):
            task.cancel()
        if self._progress_tasks:
            await asyncio.gather(*self._progress_tasks, return_exceptions=True)
        if self._cleanup_tasks:
            await asyncio.gather(*tuple(self._cleanup_tasks), return_exceptions=True)
