"""Bounded, cancellable delegation to the user's installed Codex CLI.

Only the explicit task is sent on stdin. This adapter does not read credentials,
copy conversation history, or expose raw JSONL reasoning/command payloads.
Workspace selection is restricted here; actual command writes use Codex's
workspace-write/read-only sandbox and its existing configured model identity.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import inspect
import json
from functools import lru_cache
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
from typing import Any

from .mcp_policy import minimal_environment, reject_sensitive


ProgressCallback = Callable[[dict[str, str]], Awaitable[None] | None]


def executor_runtime_root() -> Path:
    """Application-owned runtime, separate from project/reference write grants."""
    local = os.environ.get("LOCALAPPDATA") if os.name == "nt" else os.environ.get("XDG_CACHE_HOME")
    return (Path(local) if local else Path.home() / ".cache") / "ProjectAmadeus/executor-runtime"


@lru_cache(maxsize=8)
def _probe_windows_mxc(executable: str, modified_ns: int, size: int) -> bool:
    # The identity tuple invalidates the cached result when a CLI is replaced.
    # No user configuration/account store participates in this non-model probe.
    try:
        runtime = executor_runtime_root()
        runtime.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="mxc-probe-", dir=runtime, ignore_cleanup_errors=True) as temporary:
            folder = Path(temporary).resolve()
            home = folder / "codex-home"
            home.mkdir()
            result = subprocess.run(
                [executable, "-c", 'windows.sandbox="mxc"', "-c",
                 'sandbox_workspace_write={writable_roots=[],exclude_tmpdir_env_var=true,exclude_slash_tmp=true,network_access=false}',
                 "sandbox", "-P", ":read-only", "--cd", str(folder), "--", sys.executable, "-c", "pass"],
                env=minimal_environment({"CODEX_HOME": str(home)}), cwd=folder,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False


def _windows_mxc_available(executable: str) -> bool:
    try:
        info = Path(executable).stat()
    except OSError:
        return False
    return _probe_windows_mxc(executable, info.st_mtime_ns, info.st_size)


class CodingToolError(RuntimeError):
    """Static error code; exception text never contains prompts or process output."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _codex_executable() -> str | None:
    """Find native Codex, including the locally installed VS Code extension."""
    native = shutil.which("codex.exe" if os.name == "nt" else "codex")
    if native:
        return str(Path(native).resolve())
    if os.name == "nt":
        extensions = Path.home() / ".vscode/extensions"
        try:
            candidates = list(extensions.glob("openai.chatgpt-*/bin/windows-*/codex.exe"))
            candidates.sort(key=lambda path: path.stat().st_mtime, reverse=True)
            return str(candidates[0].resolve()) if candidates else None
        except OSError:
            return None
    return None


class CodexRunner:
    display_name = "Codex"
    unavailable_code = "codex_unavailable"

    def __init__(self, workspace_root: str | Path, executable: str | Path | None = None,
                 timeout_seconds: float = 900, max_output_bytes: int = 1048576,
                 idle_timeout_seconds: float = 180, process_exit_timeout_seconds: float = 5):
        if (not math.isfinite(timeout_seconds) or not 1 <= timeout_seconds <= 3600
                or not math.isfinite(idle_timeout_seconds) or not 1 <= idle_timeout_seconds <= 3600
                or not math.isfinite(process_exit_timeout_seconds) or not 0.1 <= process_exit_timeout_seconds <= 30
                or type(max_output_bytes) is not int or not 1024 <= max_output_bytes <= 16777216):
            raise ValueError("invalid_coding_tool_limits")
        self.workspace_root = Path(workspace_root).resolve()
        self.executable = str(executable) if executable is not None else _codex_executable()
        self.timeout_seconds = timeout_seconds
        self.max_output_bytes = max_output_bytes
        self.idle_timeout_seconds = idle_timeout_seconds
        self.process_exit_timeout_seconds = process_exit_timeout_seconds
        self._lock = asyncio.Lock()
        self._processes: set[asyncio.subprocess.Process] = set()
        self._closed = False

    def status(self) -> dict[str, Any]:
        executable = self.executable
        if executable:
            candidate = Path(executable)
            resolved = str(candidate.resolve()) if candidate.is_file() else shutil.which(executable)
            # Native launch only. In particular, never invoke cmd.exe to run a
            # .cmd wrapper with user-controlled task text on Windows.
            if resolved and (os.name != "nt" or Path(resolved).suffix.lower() == ".exe"):
                executable = resolved
            else:
                executable = None
        backend_available = not (os.name == "nt" and executable and not _windows_mxc_available(executable))
        return {"available": bool(executable and backend_available and self.workspace_root.is_dir() and not self._closed),
                "executable": executable, "workspace_root": str(self.workspace_root),
                "reason": "mxc_unavailable" if not backend_available else None,
                "permission_backend": "mxc" if os.name == "nt" else "native_sandbox",
                "supported_modes": ["read-only", "workspace-write"] if backend_available else [],
                "file_access": {"reference_reads": "os-readable", "business_write_root": str(self.workspace_root),
                                "external_reference_write_grants": False,
                                "runtime_state_exception": "executor-owned configuration, cache and session state"},
                "sandbox": "workspace-write", "tool": "codex",
                "timeout_seconds": self.timeout_seconds, "idle_timeout_seconds": self.idle_timeout_seconds}

    def _workspace(self, requested: str | Path | None) -> Path:
        if requested is not None and (not isinstance(requested, (str, Path)) or not str(requested).strip()):
            raise CodingToolError("invalid_workspace")
        target = Path(requested) if requested is not None else self.workspace_root
        if not target.is_absolute():
            target = self.workspace_root / target
        try:
            target = target.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            raise CodingToolError("invalid_workspace") from None
        if not target.is_dir() or not target.is_relative_to(self.workspace_root):
            raise CodingToolError("workspace_not_allowed")
        return target

    def _command(self, executable: str, workspace: Path, writable: bool) -> list[str]:
        policy = ('sandbox_workspace_write={writable_roots='
                  + json.dumps([str(self.workspace_root)] if writable else [], ensure_ascii=False)
                  + ',exclude_tmpdir_env_var=true,exclude_slash_tmp=true}')
        overrides = ["-c", policy]
        if os.name == "nt":
            # Legacy restricted-token backends can authorize delete/rename
            # through a parent ACL. Never fall back from the verified MXC path.
            overrides += ["-c", 'windows.sandbox="mxc"']
        return [executable, *overrides, "--ask-for-approval", "never", "exec", "--ephemeral", "--json", "--skip-git-repo-check", "--color", "never",
                "--sandbox", "workspace-write" if writable else "read-only", "--cd", str(workspace), "-"]

    async def _notify(self, callback: ProgressCallback | None, label: str) -> None:
        if callback is not None:
            value = callback({"status": "running", "label": label})
            if inspect.isawaitable(value):
                await value

    async def _stop(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            # Process.wait() returns immediately once the exit code is known,
            # even when a descendant still holds stdout open. Explicitly close
            # our local transports before their event loop can be destroyed.
            await self._close_pipes(process)
            return
        if os.name == "nt":
            # Best-effort termination of a live executor's attached tree.
            # Detached descendants, or descendants whose parent already exited,
            # cannot be guaranteed stopped by this PID-based mechanism.
            taskkill = Path(os.environ.get("SYSTEMROOT", "C:/Windows")) / "System32/taskkill.exe"
            try:
                killer = await asyncio.create_subprocess_exec(
                    str(taskkill), "/PID", str(process.pid), "/T", "/F",
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                await asyncio.wait_for(killer.wait(), timeout=5)
            except (OSError, TimeoutError):
                pass
        else:
            try:
                getattr(os, "killpg")(process.pid, getattr(signal, "SIGKILL"))
            except ProcessLookupError:
                pass
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        # A descendant can retain an inherited pipe after the executor exits.
        # Cleanup must not defeat the deadline or make cancellation hang forever.
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except TimeoutError:
            pass
        finally:
            await self._close_pipes(process)

    async def _close_pipes(self, process: asyncio.subprocess.Process) -> None:
        """Finish local pipe callbacks, including after the executor exits."""
        if process.stdin is not None:
            process.stdin.close()
        # asyncio.Process exposes no public close()/wait_closed() for read
        # pipes. Its transport is the stdlib's single owner of those handles.
        # Closing cancels outstanding Proactor reads without consuming output.
        transport = getattr(process, "_transport", None)
        if transport is not None:
            transport.close()
        try:
            async with asyncio.timeout(1):
                if process.stdin is not None:
                    try:
                        await asyncio.shield(process.stdin.wait_closed())
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                # On Windows close() schedules connection_lost; exit status
                # alone does not wait for those pipe/IOCP callbacks to run.
                protocol = getattr(process, "_protocol", None)
                while getattr(protocol, "_transport", None) is not None:
                    await asyncio.sleep(0)
        except TimeoutError:
            pass

    async def _write_prompt(self, process: asyncio.subprocess.Process, prompt: str) -> None:
        if process.stdin is None:
            raise CodingToolError("process_error")
        try:
            process.stdin.write(prompt.encode("utf-8"))
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            process.stdin.close()
            try:
                await process.stdin.wait_closed()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    async def run(self, prompt: str, workspace: str | Path | None = None, writable: bool = True,
                  on_event: ProgressCallback | None = None) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 16000 or "\0" in prompt:
            raise CodingToolError("invalid_prompt")
        if type(writable) is not bool:
            raise CodingToolError("invalid_sandbox")
        try:
            reject_sensitive({"prompt": prompt})
        except ValueError:
            raise CodingToolError("sensitive_input") from None
        target = self._workspace(workspace)
        # Include waiting for the serial executor and progress callbacks in the
        # caller's budget, rather than starting a fresh budget after every queued
        # task eventually obtains the lock. Cleanup has its own bounded grace.
        try:
            async with asyncio.timeout(self.timeout_seconds):
                info = await asyncio.to_thread(self.status)
                if not info["available"]:
                    raise CodingToolError(self.unavailable_code)
                if self._lock.locked():
                    await self._notify(on_event, f"{self.display_name} 正在等待上一项任务结束。")
                return await self._run(prompt, target, info["executable"], writable, on_event)
        except TimeoutError:
            raise CodingToolError("timeout") from None

    async def _run(self, prompt: str, target: Path, executable: str, writable: bool,
                   on_event: ProgressCallback | None) -> dict[str, Any]:
        async with self._lock:
            if self._closed:
                raise CodingToolError(self.unavailable_code)
            await self._notify(on_event, "Codex 正在接收任务。")
            environment = minimal_environment({})
            # CODEX_HOME is a local directory pointer, not a credential. Keep
            # custom existing login/configuration locations without reading them.
            if value := os.environ.get("CODEX_HOME"):
                environment["CODEX_HOME"] = value
            final_text = ""
            completed = failed = False
            command_count = file_change_count = 0
            terminal_deadline = None
            loop = asyncio.get_running_loop()

            async def consume(line: bytes) -> None:
                nonlocal final_text, completed, failed, command_count, file_change_count, terminal_deadline
                try:
                    event = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeError, RecursionError):
                    raise CodingToolError("invalid_process_output") from None
                if not isinstance(event, dict):
                    raise CodingToolError("invalid_process_output")
                kind = event.get("type")
                if kind == "turn.completed":
                    completed = True
                elif kind == "turn.failed":
                    failed = True
                elif kind == "item.completed" and isinstance(event.get("item"), dict):
                    item = event["item"]
                    if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                        final_text = item["text"]
                    elif item.get("type") == "command_execution":
                        command_count += 1
                        await self._notify(on_event, "Codex 已执行一项命令。")
                    elif item.get("type") == "file_change":
                        file_change_count += 1
                        await self._notify(on_event, "Codex 已处理一项文件修改。")
                elif kind == "turn.started":
                    await self._notify(on_event, "Codex 正在处理任务。")
                if (completed or failed) and terminal_deadline is None:
                    terminal_deadline = loop.time() + self.process_exit_timeout_seconds

            exit_code = await self._execute_jsonl(
                self._command(executable, target, writable), target, environment, prompt,
                consume, lambda: terminal_deadline,
            )
            result = {"tool": "codex", "workspace": str(target), "sandbox": "workspace-write" if writable else "read-only",
                      "summary": {"command_count": command_count, "file_change_count": file_change_count},
                      "trust": "untrusted_external_data"}
            if failed or exit_code != 0:
                return {**result, "status": "failed", "error": "agent_failed", "text": "Codex 未完成本次任务。"}
            if not completed or not final_text.strip():
                raise CodingToolError("incomplete_response")
            try:
                reject_sensitive(final_text)
            except ValueError:
                raise CodingToolError("sensitive_output") from None
            truncated = len(final_text) > 16000
            return {**result, "status": "completed", "text": final_text[:16000], "truncated": truncated}

    async def _execute_jsonl(
        self, command: list[str], target: Path, environment: dict[str, str], prompt: str,
        consume: Callable[[bytes], Awaitable[None]], terminal_deadline: Callable[[], float | None],
    ) -> int:
        """Shared stdio lifecycle; adapters own only their reviewed event grammar."""
        process = None
        writer = None
        loop = asyncio.get_running_loop()

        async def wait_for_output() -> bytes:
            assert process is not None and process.stdout is not None
            deadline = terminal_deadline()
            timeout = self.idle_timeout_seconds if deadline is None else max(0, deadline - loop.time())
            try:
                return await asyncio.wait_for(process.stdout.read(8192), timeout=timeout)
            except TimeoutError:
                raise CodingToolError("idle_timeout" if deadline is None else "process_exit_timeout") from None

        try:
            # run() also bounds queued work and callbacks. Keep the inherited
            # inactivity, terminal-exit, pipe and cleanup limits for each CLI.
            async with asyncio.timeout(self.timeout_seconds):
                kwargs: dict[str, Any] = ({"creationflags": subprocess.CREATE_NO_WINDOW}
                                          if os.name == "nt" else {"start_new_session": True})
                process = await asyncio.create_subprocess_exec(
                    *command, cwd=str(target), env=environment,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL, **kwargs,
                )
                self._processes.add(process)
                writer = asyncio.create_task(self._write_prompt(process, prompt))
                buffer, received = b"", 0
                assert process.stdout is not None
                while chunk := await wait_for_output():
                    received += len(chunk)
                    if received > self.max_output_bytes:
                        raise CodingToolError("output_limit")
                    buffer += chunk
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        if line.strip():
                            await consume(line)
                if buffer.strip():
                    await consume(buffer)
                await writer
                deadline = terminal_deadline()
                remaining = self.process_exit_timeout_seconds if deadline is None else max(0, deadline - loop.time())
                try:
                    return await asyncio.wait_for(process.wait(), timeout=remaining)
                except TimeoutError:
                    raise CodingToolError("process_exit_timeout") from None
        except asyncio.CancelledError:
            if process is not None:
                await asyncio.shield(self._stop(process))
            raise
        except TimeoutError:
            if process is not None:
                await self._stop(process)
            raise CodingToolError("timeout") from None
        except CodingToolError:
            if process is not None:
                await self._stop(process)
            raise
        except Exception:
            if process is not None:
                await self._stop(process)
            raise CodingToolError("process_error") from None
        finally:
            if writer is not None and not writer.done():
                writer.cancel()
                await asyncio.gather(writer, return_exceptions=True)
            if process is not None:
                await self._close_pipes(process)
                if process.returncode is not None:
                    self._processes.discard(process)

    async def close(self) -> None:
        self._closed = True
        await asyncio.gather(*(self._stop(process) for process in tuple(self._processes)))
