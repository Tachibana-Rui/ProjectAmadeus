"""Bounded transports around the official SDK's protocol implementation."""

import asyncio
from contextlib import asynccontextmanager
import os
import subprocess
from typing import AsyncIterator

import anyio
import httpx2
from mcp.shared.message import SessionMessage
from mcp.types import jsonrpc_message_adapter


class LimitedHTTPTransport(httpx2.AsyncBaseTransport):
    """Reject oversized bodies while receiving, before the MCP JSON parser."""

    def __init__(self, max_bytes: int):
        self.max_bytes = max_bytes
        self.inner = httpx2.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        response = await self.inner.handle_async_request(request)
        response.stream = LimitedHTTPStream(response.stream, self.max_bytes)
        return response

    async def aclose(self) -> None:
        await self.inner.aclose()


class LimitedHTTPStream(httpx2.AsyncByteStream):
    def __init__(self, inner, max_bytes: int):
        self.inner = inner
        self.max_bytes = max_bytes

    async def __aiter__(self) -> AsyncIterator[bytes]:
        total = 0
        async for chunk in self.inner:
            total += len(chunk)
            if total > self.max_bytes:
                await self.inner.aclose()
                raise ValueError("External MCP HTTP response exceeds configured limit")
            yield chunk

    async def aclose(self) -> None:
        await self.inner.aclose()


@asynccontextmanager
async def bounded_stdio(
    command: str, args: list[str], cwd: str, env: dict[str, str], max_bytes: int, max_request_bytes: int
):
    """Line-delimited JSON-RPC with explicit environment and a bounded reader.

    No shell, no inherited provider credentials, no untrusted stderr logging.
    Administrator-approved executable is trusted code, not an execution sandbox.
    """
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    process = await asyncio.create_subprocess_exec(
        command,
        *args,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=max_bytes + 1,
        creationflags=flags,
    )
    stdout, stdin = process.stdout, process.stdin
    assert stdout is not None and stdin is not None
    incoming_send, incoming_receive = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    outgoing_send, outgoing_receive = anyio.create_memory_object_stream[SessionMessage](0)

    async def reader():
        try:
            async with incoming_send:
                while True:
                    line = await stdout.readline()
                    if not line:
                        return
                    if len(line) > max_bytes:
                        await incoming_send.send(
                            ValueError("External MCP stdio response exceeds configured limit")
                        )
                        return
                    try:
                        message = jsonrpc_message_adapter.validate_json(line, by_name=False)
                    except ValueError:
                        await incoming_send.send(ValueError("Invalid external MCP JSON-RPC response"))
                        return
                    await incoming_send.send(SessionMessage(message))
        except ValueError:
            # StreamReader enforces the line bound even when no newline arrives.
            try:
                await incoming_send.send(ValueError("External MCP stdio line exceeds configured limit"))
            except (anyio.ClosedResourceError, anyio.BrokenResourceError):
                pass
        except (anyio.ClosedResourceError, anyio.BrokenResourceError, ConnectionError):
            pass

    async def writer():
        try:
            async with outgoing_receive:
                async for message in outgoing_receive:
                    value = (
                        message.message.model_dump_json(by_alias=True, exclude_unset=True) + "\n"
                    ).encode("utf-8")
                    if len(value) > max_request_bytes:
                        await incoming_send.send(ValueError("External MCP request exceeds configured limit"))
                        return
                    stdin.write(value)
                    await stdin.drain()
        except (anyio.ClosedResourceError, anyio.BrokenResourceError, BrokenPipeError, ConnectionError):
            pass

    tasks = [asyncio.create_task(reader()), asyncio.create_task(writer())]
    try:
        yield incoming_receive, outgoing_send
    finally:
        with anyio.CancelScope(shield=True):
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for stream in [incoming_send, incoming_receive, outgoing_send, outgoing_receive]:
                await stream.aclose()
            stdin.close()
            try:
                await stdin.wait_closed()
            except (BrokenPipeError, ConnectionError):
                pass
            if process.returncode is None:
                process.terminate()

            async def drain():
                # Drain in fixed-size blocks so pipe transports close cleanly on
                # Windows even after StreamReader rejected an oversized line.
                while await stdout.read(65536):
                    pass

            try:
                await asyncio.wait_for(asyncio.gather(process.wait(), drain()), timeout=2)
            except TimeoutError:
                if process.returncode is None:
                    process.kill()
                await process.wait()
