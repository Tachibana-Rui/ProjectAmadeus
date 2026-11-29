"""Bounded integration with the official DeepSeek Harness headless CLI.

Only the explicit task is sent on stdin. The CLI resolves its own headless
credentials; this module never opens account files or borrows Amadeus's key.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
from typing import Any

from .coding_tools import CodexRunner, CodingToolError, ProgressCallback, executor_runtime_root
from .harness_boundary import invocation_boundary, package_modules
from .mcp_policy import minimal_environment, reject_sensitive


_LOCAL_ENTRY = Path(__file__).resolve().parents[2] / ".tools/deepseek-harness/node_modules/@deepseek-ai/dsh/lib/bin.js"
_ENVIRONMENT_NAMES = (
    "DSH_HOME", "DSH_AGENTS_HOME", "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL",
    "DEEPSEEK_SEARCH_BASE_URL",
)


def _entry_from_wrapper(wrapper: str) -> str | None:
    """Resolve npm's known layout without interpreting a shell wrapper."""
    entry = Path(wrapper).parent / "node_modules/@deepseek-ai/dsh/lib/bin.js"
    return str(entry.resolve()) if entry.is_file() else None


def _harness_executable() -> str | None:
    native = shutil.which("dsh.exe" if os.name == "nt" else "dsh")
    if native:
        return str(Path(native).resolve())
    if os.name == "nt" and (wrapper := shutil.which("dsh.cmd")):
        if entry := _entry_from_wrapper(wrapper):
            return entry
    return str(_LOCAL_ENTRY.resolve()) if _LOCAL_ENTRY.is_file() else None


class DeepSeekHarnessRunner(CodexRunner):
    """Reuse Codex's workspace, cancellation and bounded stdio lifecycle."""

    display_name = "DeepSeek Harness"
    unavailable_code = "deepseek_harness_unavailable"

    def __init__(self, workspace_root: str | Path, executable: str | Path | None = None,
                 timeout_seconds: float = 900, max_output_bytes: int = 1048576,
                 idle_timeout_seconds: float = 180, process_exit_timeout_seconds: float = 5):
        super().__init__(workspace_root, executable="", timeout_seconds=timeout_seconds,
                         max_output_bytes=max_output_bytes, idle_timeout_seconds=idle_timeout_seconds,
                         process_exit_timeout_seconds=process_exit_timeout_seconds)
        self.executable = str(executable) if executable is not None else _harness_executable()
        if executable is None and self.executable and package_modules(self.executable) is None and _LOCAL_ENTRY.is_file():
            self.executable = str(_LOCAL_ENTRY.resolve())

    def status(self) -> dict[str, Any]:
        executable, node, reason = self.executable, None, None
        if executable:
            candidate = Path(executable)
            resolved = str(candidate.resolve()) if candidate.is_file() else shutil.which(executable)
            if resolved and Path(resolved).suffix.lower() in {".cmd", ".bat", ".ps1"}:
                resolved = _entry_from_wrapper(resolved)
            executable = resolved
        if not executable:
            reason = "cli_not_found"
        elif Path(executable).suffix.lower() in {".js", ".mjs"}:
            node = shutil.which("node.exe" if os.name == "nt" else "node")
            if not node:
                reason = "node_not_found"
        elif os.name == "nt" and Path(executable).suffix.lower() != ".exe":
            reason = "native_launcher_required"
        modules = package_modules(executable) if executable else None
        if executable and modules is None:
            reason = "boundary_adapter_unavailable"
        runtime = executor_runtime_root().resolve()
        if runtime.is_relative_to(self.workspace_root):
            reason = "executor_runtime_conflict"
        if not self.workspace_root.is_dir():
            reason = "workspace_unavailable"
        if self._closed:
            reason = "closed"
        return {
            "available": reason is None, "reason": reason, "executable": executable,
            "node_executable": node, "workspace_root": str(self.workspace_root),
            "tool": "deepseek_harness", "supported_modes": ["read-only", "workspace-write"] if reason is None else [],
            "permission_backend": "windows_acl_with_fs_boundary" if os.name == "nt" else "native_with_fs_boundary",
            "file_access": {"reference_reads": "os-readable", "business_write_root": str(self.workspace_root),
                            "external_reference_write_grants": False,
                            "runtime_state_exception": "executor-owned configuration, cache, session state and per-task private temp",
                            "runtime_root": str(runtime)},
            "sandbox": "workspace-write", "sandbox_scope": "file_writes",
            "read_confinement": False if os.name == "nt" else None,
            "network_confinement": False if os.name == "nt" else None,
            "configuration_checked": False,
            "authentication": "not_checked",
            "dedicated_environment_configured": bool(os.environ.get("DEEPSEEK_API_KEY", "").strip()),
            "credential_mode": "harness_launch_environment",
            "timeout_seconds": self.timeout_seconds, "idle_timeout_seconds": self.idle_timeout_seconds,
        }

    def _command(self, executable: str, workspace: Path, writable: bool,
                 boundary_patch: Path | None = None) -> list[str]:
        prefix = [executable]
        if Path(executable).suffix.lower() in {".js", ".mjs"}:
            node = self.status()["node_executable"]
            if not node:
                raise CodingToolError(self.unavailable_code)
            prefix = [node, executable]
        if boundary_patch is None:
            raise CodingToolError("boundary_adapter_unavailable")
        return [*prefix, "--profile", "headless", "--patch", str(boundary_patch), "--json", "--permission-mode",
                "workspace-write" if writable else "read-only", "--approval-policy", "never", "-"]

    async def _run(self, prompt: str, target: Path, executable: str, writable: bool,
                   on_event: ProgressCallback | None) -> dict[str, Any]:
        async with self._lock:
            if self._closed:
                raise CodingToolError(self.unavailable_code)
            await self._notify(on_event, "DeepSeek Harness 正在接收任务。")
            # Only dedicated, documented Harness routing/credential names are
            # inherited. No ARK/OPENAI key, CLI override, or Node startup hook.
            environment = minimal_environment({
                name: value for name in _ENVIRONMENT_NAMES
                if (value := os.environ.get(name)) and not value.startswith("()")
            })
            final_text = ""
            final_seen = completed = failed = configuration_required = False
            tool_call_count = tool_result_count = 0
            terminal_deadline = None
            loop = asyncio.get_running_loop()

            async def consume(line: bytes) -> None:
                nonlocal final_text, final_seen, completed, failed, configuration_required
                nonlocal terminal_deadline, tool_call_count, tool_result_count
                try:
                    event = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeError, RecursionError):
                    raise CodingToolError("invalid_process_output") from None
                if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                    raise CodingToolError("invalid_process_output")
                kind = event["type"]
                if kind == "final":
                    if final_seen or not isinstance(event.get("text"), str):
                        raise CodingToolError("invalid_process_output")
                    final_seen, final_text = True, event["text"]
                    reason = event.get("reason")
                    if isinstance(reason, dict):
                        completed = reason.get("kind") == "completed"
                        error = reason.get("error")
                        if isinstance(error, dict):
                            configuration_required = error.get("code") == "MISSING_CREDENTIAL"
                        failed = failed or reason.get("kind") == "error"
                elif kind == "error":
                    failed = True
                    # Startup error events expose a message but no structured
                    # error code. Never return or log that potentially private text.
                    message = event.get("message")
                    if isinstance(message, str) and "MISSING_CREDENTIAL" in message:
                        configuration_required = True
                elif kind == "tool_call":
                    tool_call_count += 1
                    await self._notify(on_event, "DeepSeek Harness 正在调用一项工具。")
                elif kind == "tool_result":
                    tool_result_count += 1
                    await self._notify(on_event, "DeepSeek Harness 已收到一项工具结果。")
                elif kind == "status" and event.get("phase") == "turn_start":
                    await self._notify(on_event, "DeepSeek Harness 正在处理任务。")
                # `thinking`, interim `text`, raw inputs/results and session ids
                # never enter user progress. Only the lossless `final` is returned.
                if (final_seen or failed) and terminal_deadline is None:
                    terminal_deadline = loop.time() + self.process_exit_timeout_seconds

            modules = package_modules(executable)
            if modules is None:
                raise CodingToolError("boundary_adapter_unavailable")
            with invocation_boundary(modules, self.workspace_root, writable, working_directory=target) as boundary:
                environment["TEMP"] = environment["TMP"] = str(boundary["temp"])
                exit_code = await self._execute_jsonl(
                    self._command(executable, target, writable, boundary["patch"]), target, environment, prompt,
                    consume, lambda: terminal_deadline,
                )
            result = {"tool": "deepseek_harness", "workspace": str(target),
                      "sandbox": "workspace-write" if writable else "read-only",
                      "summary": {"tool_call_count": tool_call_count, "tool_result_count": tool_result_count},
                      "trust": "untrusted_external_data"}
            if configuration_required:
                return {**result, "status": "failed", "error": "configuration_required",
                        "text": "请为 DeepSeek Harness 单独配置 DEEPSEEK_API_KEY；它不会使用 Amadeus 的聊天密钥或自动复用 Desktop 登录。"}
            if failed or exit_code != 0 or (final_seen and not completed):
                return {**result, "status": "failed", "error": "agent_failed",
                        "text": "DeepSeek Harness 未完成本次任务。"}
            if not final_seen or not completed or not final_text.strip():
                raise CodingToolError("incomplete_response")
            if (key := environment.get("DEEPSEEK_API_KEY")) and key in final_text:
                raise CodingToolError("sensitive_output")
            try:
                reject_sensitive(final_text)
            except ValueError:
                raise CodingToolError("sensitive_output") from None
            return {**result, "status": "completed", "text": final_text[:16000],
                    "truncated": len(final_text) > 16000}
