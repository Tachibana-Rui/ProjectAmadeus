"""REST, SSE and browser entry point; business logic is transport independent."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
import anyio
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from pathlib import Path
from typing import Any, Callable, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from urllib.parse import quote, unquote, unquote_to_bytes, urlsplit

from . import __version__
from .config import Settings, load_settings
from .contracts import Principal
from .security import SecurityMiddleware
from .speech_voices import VoiceSelectionError
from .workbench import WorkSettings, Workbench
from .core.runtime import opaque

STATIC = Path(__file__).parent / "web"
_VIEW_MAX_BYTES = 2 * 1024 * 1024
_VIEW_MAX_CHARS = 200_000


def _resolve_view_path(raw: str, workspace: Path) -> Path:
    value = raw.strip()
    if not value or "\0" in value:
        raise ValueError("invalid file path")
    if value.lower().startswith("file://"):
        parsed = urlsplit(value)
        value = unquote(parsed.path)
        if os.name == "nt" and re.match(r"^/[A-Za-z]:", value):
            value = value[1:]
    value = value.strip().strip("\"'")
    if not value:
        raise ValueError("invalid file path")
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path(workspace) / path
    return path.resolve()


def _private_view_path(path: Path, settings: Settings) -> bool:
    resolved = path.resolve()
    private_files = (
        settings.path(settings.api_key_file),
        settings.path(settings.auth_file),
        settings.path(settings.external_servers_file),
        settings.path("config/message_feed.json"),
        settings.path("api/llm.json"),
        settings.path("api/search.json"),
        settings.path("api/work-tools.json"),
        settings.path("api/cline-bridge.json"),
        settings.path("ds-api-key-amadeus.txt"),
    )
    for candidate in private_files:
        try:
            if resolved == candidate.resolve():
                return True
        except OSError:
            continue
    lowered_name = resolved.name.lower()
    if (lowered_name.startswith((".env", "apikey", ".llm-", ".search-"))
            or resolved.suffix.lower() in {".token", ".pem", ".key", ".p12", ".pfx"}):
        return True
    lowered_parts = {part.lower() for part in resolved.parts}
    if lowered_parts & {".ssh", ".aws", ".gnupg", ".credentials", ".git"}:
        return True
    try:
        from .coding_tools import executor_runtime_root

        if resolved.is_relative_to(executor_runtime_root().resolve()):
            return True
    except (OSError, ValueError):
        pass
    try:
        if resolved.is_relative_to(settings.path(settings.runtime_dir)):
            return True
    except (OSError, ValueError):
        pass
    return False



class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SessionInput(Input):
    mode: Literal["research", "immersive"] = "research"
    timeline: str = Field(default="all", max_length=80)
    spoilers: bool = True
    task_id: str | None = Field(default=None, max_length=128)


class ChatInput(Input):
    message: str = Field(default="", max_length=16000)
    context_handles: list[str] = Field(default_factory=list, max_length=20)
    web_search: bool = Field(default=False, strict=True)
    attachments: list[str] = Field(default_factory=list, max_length=8)
    interaction: Literal["head", "cheek", "shoulder", "hand", "chest"] | None = None
    tool_mode: Literal["off", "read-only", "workspace-write"] = "off"
    executor: Literal["codex", "deepseek-harness"] | None = None
    phone_tools: bool = Field(default=False, strict=True)
    phone_screen: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def has_content(self):
        if self.interaction and self.attachments:
            raise ValueError("Avatar interactions cannot upload attachments")
        if (self.phone_tools or self.phone_screen) and (
            self.interaction or self.tool_mode != "off" or not self.message.strip()
        ):
            raise ValueError("Phone tools require a chat message and run separately from work tools")
        if not self.message.strip() and not self.attachments and not self.interaction:
            raise ValueError("A message or attachment is required")
        return self


class SpeechPrepareInput(Input):
    session_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=6000)


class SpeechInput(Input):
    session_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=600)
    speech_id: str | None = Field(default=None, max_length=128, pattern=r"^[\w-]+$")
    segment_index: int | None = Field(default=None, ge=1, le=600, strict=True)
    segment_count: int | None = Field(default=None, ge=1, le=600, strict=True)

    @model_validator(mode="after")
    def valid_segment(self):
        if (self.segment_index is None) != (self.segment_count is None):
            raise ValueError("Segment index and count must occur together")
        if self.segment_index is not None and self.segment_count is not None and self.segment_index > self.segment_count:
            raise ValueError("Segment index exceeds count")
        if self.segment_index is not None and self.speech_id is None:
            raise ValueError("Segment correlation requires a preparation ID")
        return self


class SpeechVoiceInput(Input):
    model: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9.-]*$")
    language: str = Field(min_length=2, max_length=8, pattern=r"^[a-z]{2}$")


class SpeechPlaybackInput(Input):
    session_id: str = Field(min_length=1, max_length=128)
    speech_id: str = Field(min_length=1, max_length=128, pattern=r"^[\w-]+$")
    segment_index: int | None = Field(default=None, ge=1, le=600, strict=True)
    segment_count: int = Field(ge=1, le=600, strict=True)
    status: Literal["completed", "failed", "cancelled"]
    error_code: Literal["client_stream_error", "client_playback_error", "client_cancelled"] | None = None


class SessionModeInput(Input):
    mode: Literal["research", "immersive"]


class SessionMetadataInput(Input):
    title: str | None = Field(default=None, min_length=1, max_length=80)
    pinned: bool | None = Field(default=None, strict=True)
    archived: bool | None = Field(default=None, strict=True)
    category: Literal["research", "immersive"] | None = None
    project: str | None = Field(default=None, max_length=80)
    title_source: Literal["auto"] | None = None

    @model_validator(mode="after")
    def has_change(self):
        if all(
            value is None
            for value in (self.title, self.pinned, self.archived, self.category,
                          self.project, self.title_source)
        ):
            raise ValueError("At least one metadata field is required")
        if self.title_source is not None and any(
            value is not None for value in (self.title, self.category, self.project)
        ):
            raise ValueError("title_source cannot be combined with title, category or project")
        return self


class SessionNoteInput(Input):
    note: str = Field(default="", max_length=2000)


class CharacterMemorySettingsInput(Input):
    enabled: bool = Field(strict=True)


class ToolDecisionInput(Input):
    approved: bool = Field(strict=True)


class SearchInput(Input):
    query: str = Field(min_length=1, max_length=4000)
    purpose: Literal["lore", "style", "research"] = "research"
    timeline: str = Field(default="all", max_length=120)
    spoilers: bool = True
    task_id: str | None = None


class ResearchInput(Input):
    objective: str = Field(min_length=1, max_length=2000)
    workflow: Literal["review", "experiment", "analysis"] = "review"
    acceptance_level: Literal["loose", "moderate", "strict"] | None = None


class ActionInput(Input):
    action: Literal["confirm", "pause", "resume", "cancel"]
    changes: dict[str, Any] | None = None


class SynthesizeInput(Input):
    context_handles: list[str] = Field(default_factory=list, max_length=20)
    web_search: bool = Field(default=False, strict=True)
    acceptance_level: Literal["loose", "moderate", "strict"] | None = None


class IngestInput(Input):
    text: str = Field(min_length=1, max_length=180000)
    metadata: dict[str, Any]


class ToolInput(Input):
    server: str = Field(min_length=1, max_length=120)
    tool: str = Field(min_length=1, max_length=200)
    arguments: dict[str, Any] = Field(default_factory=dict)
    task_id: str = Field(min_length=1, max_length=128)
    approval: str | None = None


class ResourceInput(Input):
    server: str
    uri: str
    task_id: str


class ApprovalInput(ToolInput):
    caller_agent: str | None = None


class PromptInput(Input):
    server: str
    name: str
    arguments: dict[str, str] = Field(default_factory=dict)
    task_id: str


class PublishInput(Input):
    manifest_path: str = Field(min_length=1, max_length=1024)


class LLMSettingsInput(Input):
    provider: Literal["ark", "openai"]
    base_url: str = Field(min_length=1, max_length=2048)
    model: str = Field(min_length=1, max_length=200)
    api_key: SecretStr | None = None
    web_search_enabled: bool | None = Field(default=None, strict=True)


class SearchSettingsInput(Input):
    provider: Literal["deepseek"] = "deepseek"
    enabled: bool = Field(default=False, strict=True)
    base_url: str = Field(default="https://api.deepseek.com/v1", min_length=1, max_length=2048)
    api_key: SecretStr | None = None
    max_results: int = Field(default=5, ge=1, le=10, strict=True)
    fetch_pages: int = Field(default=2, ge=0, le=3, strict=True)
    timeout_seconds: float = Field(default=20, ge=1, le=60)


class PromptSettingsInput(Input):
    mode: Literal["research", "immersive"]
    prompt: str = Field(default="", max_length=20000)


def identity(request: Request) -> Principal:
    return request.state.principal


def create_app(
    settings: Settings | None = None,
    *,
    runtime: Any = None,
    knowledge: Any = None,
    provider: Any = None,
    enable_mcp: bool = True,
    speech: Any = None,
    media: Any = None,
    provider_factory: Callable[[Settings], Any] | None = None,
    search_factory: Callable[[Settings], Any] | None = None,
    message_feed: Any = None,
) -> FastAPI:
    settings = settings or load_settings()
    if knowledge is None:
        from .knowledge import KnowledgeService

        knowledge = KnowledgeService(settings)
    if runtime is None:
        from .core import Runtime

        runtime = Runtime(settings, knowledge, provider=provider)
    from .model_settings import ModelSettingsManager
    from .providers import ArkProvider

    model_settings = ModelSettingsManager(settings, runtime, provider_factory or ArkProvider)
    from .search_service import ExternalSearchManager, SearchConfigBusy, SearchError
    from .search_config import SearchConfigError

    if search_factory is not None:
        runtime.external_search = search_factory(settings)
    elif not hasattr(runtime, "external_search"):
        runtime.external_search = ExternalSearchManager(settings)
    external_search = runtime.external_search
    from .mcp_host import MCPHost

    host = MCPHost(settings)
    workbench = Workbench(settings, host)
    if message_feed is None:
        from .message_feed import MessageFeed
        from .feed_ssh import build_ssh_collector
        message_feed = MessageFeed(settings, collector_factories={"ssh_snapshot": build_ssh_collector},
                                   secrets=lambda: (settings.key(), *external_search.secrets()))
    workbench.message_feed = message_feed
    runtime.workbench = workbench
    if speech is None:
        from .speech import SpeechService

        speech = SpeechService(settings)
    from .presentation import SpeechPresenter
    from .speech import SpeechError, simplified_chinese
    from .providers import ProviderError
    from .core.errors import ResearchStateError

    presenter = SpeechPresenter(settings, runtime, speech)
    mcp = None
    mcp_app = None
    if enable_mcp:
        from .mcp_server import create_mcp

        mcp = create_mcp(runtime, settings, identity)
        mcp_app = mcp.http_app

    from .mobile import Calls, Devices, register_mobile
    from .phone_tools import PhoneTools, PhoneTurn

    devices = Devices(settings.path(settings.runtime_dir) / "mobile.sqlite3") if settings.mobile_endpoints else None
    calls = Calls()
    phone_tools = PhoneTools()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with AsyncExitStack() as stack:
            await knowledge.start()
            stack.push_async_callback(knowledge.close)
            await runtime.start()
            stack.push_async_callback(runtime.close)
            await message_feed.start()
            stack.push_async_callback(message_feed.close)
            if hasattr(runtime, "db"):
                await asyncio.to_thread(media_service().purge)
            stack.push_async_callback(host.close)
            stack.push_async_callback(workbench.close)
            stack.push_async_callback(speech.close)
            if hasattr(speech, "start_background"):
                speech.start_background()
            if mcp_app is not None:
                await stack.enter_async_context(mcp_app.router.lifespan_context(mcp_app))
            if devices is not None:
                await stack.enter_async_context(calls.running())
            yield

    app = FastAPI(
        title="Amadeus Research Assistant",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
    )
    app.state.runtime = runtime
    app.state.knowledge = knowledge
    app.state.settings = settings
    app.state.mcp_host = host
    app.state.workbench = workbench
    app.state.message_feed = message_feed
    app.state.media = media
    app.state.speech = speech
    from .local_environment import LocalEnvironment
    runtime.local_environment = LocalEnvironment(
        settings, speech=speech, workbench=workbench, events=runtime.recent_speech_events,
    ) if hasattr(runtime, "recent_speech_events") else LocalEnvironment(settings, speech=speech, workbench=workbench)
    app.state.model_settings = model_settings
    app.state.external_search = external_search
    from .live2d_models import Live2DModels, Live2DError

    live2d = Live2DModels(settings)
    app.state.live2d = live2d
    app.add_middleware(SecurityMiddleware, settings=settings, devices=devices)

    @app.exception_handler(Live2DError)
    async def invalid_live2d(request: Request, exc: Live2DError):
        return JSONResponse({"error": str(exc), "code": exc.code}, status_code=exc.status)

    @app.get("/api/live2d/catalog")
    async def live2d_catalog(request: Request):
        principal = identity(request)
        principal.require("settings:read")
        result = await asyncio.to_thread(live2d.catalog)
        try:
            principal.require("settings:write")
            result["can_write"] = True
        except PermissionError:
            result["can_write"] = False
        return result

    @app.get("/api/live2d/settings")
    async def live2d_settings(request: Request):
        identity(request).require("settings:read")
        return live2d.settings()

    @app.put("/api/live2d/settings")
    async def save_live2d_settings(payload: dict[str, Any], request: Request):
        identity(request).require("settings:write")
        return await asyncio.to_thread(live2d.save_settings, payload)

    @app.post("/api/live2d/models/register")
    async def register_live2d(payload: dict[str, Any], request: Request):
        identity(request).require("settings:write")
        return await asyncio.to_thread(live2d.register, payload)

    @app.delete("/api/live2d/models/{model_id}")
    async def remove_live2d(model_id: str, request: Request):
        identity(request).require("settings:write")
        return await asyncio.to_thread(live2d.remove, model_id)

    @app.get("/api/live2d/models/{model_id}/assets/{relative:path}")
    async def live2d_asset(model_id: str, relative: str, request: Request):
        identity(request).require("settings:read")
        # Decode exactly once from the ASGI wire path. Some ASGI clients decode
        # percent escapes twice in scope.path; literal author filenames such as
        # "%2f.png" must not turn into directory separators.
        raw_path = request.scope.get("raw_path", b"")
        prefix = f"/api/live2d/models/{model_id}/assets/".encode("utf-8")
        if raw_path.startswith(prefix):
            try:
                relative = unquote_to_bytes(raw_path[len(prefix):]).decode("utf-8")
            except UnicodeError:
                raise Live2DError("模型资源路径编码无效。", "live2d_path_invalid") from None
        resource = await asyncio.to_thread(live2d.asset, model_id, relative)
        if isinstance(resource, dict):
            return JSONResponse(resource)
        return FileResponse(resource)

    def search_capabilities() -> dict[str, Any]:
        available = bool(external_search.available)
        native = settings.llm_provider == "ark" and settings.web_search_enabled
        return {
            "web_search_supported": available or settings.llm_provider == "ark",
            "web_search_enabled": available or native,
            "native_web_search_enabled": native,
            "web_search_mode": "external" if available else "native" if native else "none",
        }

    def media_service():
        if app.state.media is None:
            from .media import MediaService

            app.state.media = MediaService(settings, runtime.db)
        return app.state.media

    async def speech_authorize(request: Request, session_id: str) -> Principal:
        principal = identity(request)
        session = await runtime.get_session(principal, session_id)
        principal.require("chat:write", session.get("task_id"))
        return principal

    async def speech_request_metadata(principal: Principal, data: SpeechInput) -> dict[str, Any]:
        from .core.safety import digest
        if data.speech_id is not None:
            row = runtime.db.get("trace", data.speech_id, principal)
            preparation = row["payload"]
            if (row["agent"] != principal.agent_id or row["session"] != data.session_id
                    or preparation.get("action") != "speech.translate"):
                raise LookupError("Speech preparation was not found in this session")
            count = preparation.get("metadata", {}).get("segment_count")
            if data.segment_count is not None and data.segment_count != count:
                raise ValueError("Speech segment count does not match preparation")
            if data.segment_index is None:
                raise ValueError("A prepared speech request requires a segment index")
            plan = runtime.db.get("speech_preparation", data.speech_id, principal)
            if plan["agent"] != principal.agent_id or plan["session"] != data.session_id:
                raise LookupError("Speech preparation was not found in this session")
            hashes = plan["payload"].get("segment_hashes", [])
            if data.segment_index > len(hashes) or hashes[data.segment_index - 1] != digest(data.text):
                raise ValueError("Speech segment text does not match preparation")
        return {"phase": "synthesis", "observation_source": "host",
                "input_sha256": digest(data.text), "input_chars": len(data.text),
                **{key: getattr(data, key) for key in ("speech_id", "segment_index", "segment_count")
                   if getattr(data, key) is not None}}

    async def audit_speech(principal: Principal, session_id: str, action: str, metadata: dict[str, Any]):
        # Diagnostics must not interrupt playback or resurrect a deleted session.
        try:
            return await runtime.record_trace(principal, action, metadata, session_id=session_id)
        except Exception:
            return None

    async def close_speech_stream(iterator) -> bool:
        try:
            await iterator.aclose()
            return False
        except (Exception, asyncio.CancelledError):
            # Keep the original failure and final observation even if the
            # worker's cancellation/drain path also fails.
            return True

    async def cancellable(request: Request, operation):
        task = asyncio.create_task(operation)
        try:
            while not task.done():
                if await request.is_disconnected():
                    raise HTTPException(status_code=499, detail="Request cancelled")
                await asyncio.wait({task}, timeout=0.2)
            return await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    @app.exception_handler(SpeechError)
    async def speech_failed(request: Request, exc: SpeechError):
        return JSONResponse(
            {"error": speech_error_message(exc.code), "code": exc.code}, status_code=503
        )

    @app.exception_handler(VoiceSelectionError)
    async def invalid_voice_selection(request: Request, exc: VoiceSelectionError):
        return JSONResponse(
            {"error": "该声音模型或语言不在本机已配置的声线目录中。", "code": exc.code},
            status_code=400,
        )

    def speech_error_message(code: str) -> str:
        return {
            "speech_token_limit": "该段语音已自动拆短重试，仍达到生成上限，未完整完成；可重播该段或缩短文本。",
            "speech_cancelled": "本次语音合成已取消，已生成的片段不代表完整成功。",
            "speech_timeout": "本地语音生成超时，已生成的片段不代表完整成功。",
            "speech_busy": "语音引擎正忙，请等待当前朗读或预热结束后再切换。",
            "speech_config_unwritable": "无法保存声线设置，请检查 config/speech.json 的写入权限后重试。",
        }.get(code, "本地语音处理未完成，请查看语音状态或重试。")

    @app.exception_handler(ProviderError)
    async def model_failed(request: Request, exc: ProviderError):
        message = "语音准备未完成；中文回答不受影响。"
        if exc.code == "speech_not_ready":
            message = "角色语音模型尚未就绪，请先完成本地语音模型安装。"
        elif exc.code == "account_overdue":
            from .providers.errors import ACCOUNT_OVERDUE_MESSAGE

            message = ACCOUNT_OVERDUE_MESSAGE
        from .providers.errors import model_error_message

        message = model_error_message(exc.code, settings.llm_provider) or message
        return JSONResponse({"error": message, "code": exc.code}, status_code=503)

    from .llm_config import LLMConfigError
    from .model_settings import ModelSettingsBusy

    @app.exception_handler(LLMConfigError)
    async def invalid_model_settings(request: Request, exc: LLMConfigError):
        return JSONResponse({"error": str(exc), "code": "invalid_model_settings"}, status_code=400)

    @app.exception_handler(ModelSettingsBusy)
    async def model_settings_busy(request: Request, exc: ModelSettingsBusy):
        return JSONResponse({"error": str(exc), "code": "configuration_busy"}, status_code=409)

    @app.exception_handler(SearchConfigError)
    async def invalid_search_settings(request: Request, exc: SearchConfigError):
        return JSONResponse({"error": str(exc), "code": "invalid_search_settings"}, status_code=400)

    @app.exception_handler(SearchConfigBusy)
    async def search_settings_busy(request: Request, exc: SearchConfigBusy):
        return JSONResponse({"error": str(exc), "code": "search_configuration_busy"}, status_code=409)

    @app.exception_handler(SearchError)
    async def search_failed(request: Request, exc: SearchError):
        from .providers.errors import model_error_message

        message = model_error_message(exc.code, settings.llm_provider) or "独立搜索请求未完成，请检查搜索设置后重试。"
        return JSONResponse({"error": message, "code": exc.code}, status_code=503)

    @app.exception_handler(PermissionError)
    async def forbidden(request: Request, exc: PermissionError):
        return JSONResponse({"error": "Access denied for this identity or task"}, status_code=403)

    @app.exception_handler(LookupError)
    async def missing(request: Request, exc: LookupError):
        return JSONResponse({"error": "Resource not found"}, status_code=404)

    @app.exception_handler(ResearchStateError)
    async def research_state_conflict(request: Request, exc: ResearchStateError):
        return JSONResponse({"error": str(exc), "code": exc.code}, status_code=409)

    @app.exception_handler(ValueError)
    async def invalid(request: Request, exc: ValueError):
        return JSONResponse(
            {"error": "Invalid input or conflicting state", "kind": type(exc).__name__}, status_code=400
        )

    @app.exception_handler(RequestValidationError)
    async def validation(request: Request, exc: RequestValidationError):
        # Pydantic's default input field may contain handoff contents/credentials.
        errors = [{"loc": list(e["loc"]), "type": e["type"]} for e in exc.errors()]
        return JSONResponse({"error": "Validation failed", "fields": errors}, status_code=422)

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception):
        return JSONResponse(
            {"error": "Internal operation failed; no credentials are included in diagnostics"},
            status_code=500,
        )

    @app.get("/")
    async def home():
        return FileResponse(STATIC / "index.html")

    @app.get("/app.js")
    async def javascript():
        return FileResponse(STATIC / "app.js", media_type="text/javascript")

    @app.get("/markdown.js")
    async def markdown_javascript():
        return FileResponse(STATIC / "markdown.js", media_type="text/javascript")

    @app.get("/work-tools.js")
    async def work_tools_javascript():
        return FileResponse(STATIC / "work-tools.js", media_type="text/javascript")

    @app.get("/message-feed.js")
    async def message_feed_script():
        return FileResponse(STATIC / "message-feed.js", media_type="text/javascript")

    @app.get("/style.css")
    async def stylesheet():
        return FileResponse(STATIC / "style.css", media_type="text/css")

    @app.get("/live2d.js")
    async def avatar_javascript():
        return FileResponse(STATIC / "live2d.js", media_type="text/javascript")

    @app.get("/avatar-cubism.js")
    async def cubism_javascript():
        return FileResponse(STATIC / "avatar-cubism.js", media_type="text/javascript")

    @app.get("/avatar-cubism2.js")
    async def cubism2_javascript():
        return FileResponse(STATIC / "avatar-cubism2.js", media_type="text/javascript")

    @app.get("/live2d-settings.js")
    async def live2d_settings_javascript():
        return FileResponse(STATIC / "live2d-settings.js", media_type="text/javascript")

    @app.get("/avatar-rig.js")
    async def avatar_rig_javascript():
        return FileResponse(STATIC / "avatar-rig.js", media_type="text/javascript")

    @app.get("/media-ui.js")
    async def media_javascript():
        return FileResponse(STATIC / "media-ui.js", media_type="text/javascript")

    @app.get("/mobile.js")
    async def mobile_ui_script():
        return FileResponse(STATIC / "mobile.js", media_type="text/javascript")

    @app.get("/mobile-pair.js")
    async def mobile_pair_script():
        return FileResponse(STATIC / "mobile-pair.js", media_type="text/javascript")

    if devices is not None:
        app.include_router(register_mobile(settings, STATIC, devices, calls, runtime, media_service, phone_tools))

    app.mount("/assets", StaticFiles(directory=STATIC / "assets", check_dir=False), name="avatar-assets")
    app.mount("/vendor", StaticFiles(directory=STATIC / "vendor", check_dir=False), name="avatar-runtime")

    @app.get("/api/speech/status")
    async def speech_status(request: Request):
        identity(request).require("chat:read")
        return speech.status()

    @app.post("/api/speech/prepare")
    async def prepare_speech(data: SpeechPrepareInput, request: Request):
        return await cancellable(request, presenter.prepare(identity(request), data.session_id, data.text))

    @app.post("/api/speech/prepare/stream")
    async def prepare_speech_stream(data: SpeechPrepareInput, request: Request):
        """Translate and emit each finished sentence so TTS can start immediately."""
        iterator = presenter.prepare_stream(identity(request), data.session_id, data.text)
        try:
            first = await cancellable(request, anext(iterator))
        except StopAsyncIteration:
            raise ValueError("No speakable text remains") from None

        async def lines():
            try:
                event = first
                while True:
                    if await request.is_disconnected():
                        return
                    yield json.dumps(event, ensure_ascii=False) + "\n"
                    try:
                        event = await anext(iterator)
                    except StopAsyncIteration:
                        return
            except (ProviderError, ValueError, SpeechError) as exc:
                code = getattr(exc, "code", None)
                code = code if isinstance(code, str) and len(code) <= 80 and code.replace("_", "").isalnum() \
                    else "speech_translation_failed"
                message = "语音翻译未完成，中文回答不受影响。"
                if code == "speech_not_ready":
                    message = "角色语音模型尚未就绪，请先完成本地语音模型安装。"
                elif code == "speech_translation_invalid":
                    message = "语音翻译结果无效，中文回答不受影响。"
                yield json.dumps({"type": "error", "code": code, "message": message},
                                 ensure_ascii=False) + "\n"
            except asyncio.CancelledError:
                raise
            except Exception:
                yield json.dumps({"type": "error", "code": "speech_translation_failed",
                                  "message": "语音翻译未完成，中文回答不受影响。"},
                                 ensure_ascii=False) + "\n"
            finally:
                with anyio.CancelScope(shield=True):
                    try:
                        await iterator.aclose()
                    except Exception:
                        pass

        return StreamingResponse(lines(), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.post("/api/speech/warmup", status_code=202)
    async def warmup_speech(request: Request):
        identity(request).require("chat:write")
        speech.start_background(retry=True)
        return speech.status()

    @app.put("/api/speech/voice")
    async def set_speech_voice(data: SpeechVoiceInput, request: Request):
        identity(request).require("settings:write")
        result = await speech.set_voice(data.model, data.language)
        tts = result.get("tts") if isinstance(result, dict) else None
        label = tts.get("voice_label") if isinstance(tts, dict) else None
        message = "已切换声音模型与语言。"
        if isinstance(label, str) and label:
            message = f"已切换为{label}。"
        return {**result, "message": message}

    @app.post("/api/speech/synthesize")
    async def synthesize_speech(data: SpeechInput, request: Request):
        principal = await speech_authorize(request, data.session_id)
        from .core.safety import contains_secret

        if contains_secret(data.text, settings.key()):
            raise ValueError("Remove credentials before speech generation")
        metadata = await speech_request_metadata(principal, data)
        started = time.monotonic()
        try:
            result = await cancellable(request, speech.synthesize(data.text))
        except BaseException as exc:
            await audit_speech(principal, data.session_id, "speech.stream", {
                **metadata, "status": "cancelled" if isinstance(exc, (asyncio.CancelledError, HTTPException))
                or isinstance(exc, SpeechError) and exc.code == "speech_cancelled" else "failed",
                "error_code": exc.code if isinstance(exc, SpeechError) else "speech_generation_failed",
                "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
            })
            raise
        await audit_speech(principal, data.session_id, "speech.stream", {
            **metadata, "status": "completed", "sample_rate": result.sample_rate,
            "duration_seconds": result.duration_seconds,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
        })
        return Response(
            content=result.audio,
            media_type=result.mime_type,
            headers={
                "X-Amadeus-Voice": quote(result.voice_label),
                "X-Amadeus-Character-Voice": str(result.character_voice).lower(),
                "X-Amadeus-Audio-Duration": str(result.duration_seconds),
            },
        )

    @app.post("/api/speech/stream")
    async def stream_speech(data: SpeechInput, request: Request):
        principal = await speech_authorize(request, data.session_id)
        from .core.safety import contains_secret

        if contains_secret(data.text, settings.key()):
            raise ValueError("Remove credentials before speech generation")
        metadata = {**await speech_request_metadata(principal, data), "request_id": opaque("speech")}
        started = time.monotonic()
        await audit_speech(principal, data.session_id, "speech.stream", {**metadata, "status": "started"})
        iterator = speech.stream(data.text)
        try:
            first = await cancellable(request, anext(iterator))
        except BaseException as exc:
            with anyio.CancelScope(shield=True):
                cleanup_failed = await close_speech_stream(iterator)
                await audit_speech(principal, data.session_id, "speech.stream", {
                    **metadata, "status": "cancelled" if isinstance(exc, (asyncio.CancelledError, HTTPException))
                    or isinstance(exc, SpeechError) and exc.code == "speech_cancelled" else "failed",
                    "chunks": 0, "samples": 0, "sample_rate": 24000,
                    "error_code": exc.code if isinstance(exc, SpeechError) else "speech_generation_failed",
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
                    **({"cleanup_failed": True} if cleanup_failed else {}),
                })
            raise

        async def pcm_lines():
            terminal, error_code, chunks, samples = "cancelled", None, 0, 0
            recovery: dict[str, Any] = {}
            try:
                event = first
                while True:
                    if await request.is_disconnected():
                        return
                    if event["type"] == "audio":
                        chunks += 1
                        samples += len(base64.b64decode(event["audio"], validate=True)) // 2
                    elif event["type"] == "done":
                        if event.get("cancelled"):
                            raise SpeechError("speech_cancelled")
                        terminal = "completed"
                        for key in ("generation_attempts", "recovery_count", "atomic_units",
                                    "discarded_samples", "max_recovery_depth"):
                            if type(event.get(key)) is int and 0 <= event[key] <= 100_000_000:
                                recovery[key] = event[key]
                        if event.get("atomic_audio") is True:
                            recovery["atomic_audio"] = True
                    yield json.dumps(event, ensure_ascii=False) + "\n"
                    try:
                        event = await anext(iterator)
                    except StopAsyncIteration:
                        break
                    if terminal == "completed":
                        raise SpeechError("speech_generation_failed")
                if terminal != "completed":
                    raise SpeechError("speech_stream_interrupted")
            except SpeechError as exc:
                terminal = "cancelled" if exc.code == "speech_cancelled" else "failed"
                error_code = exc.code
                yield json.dumps({"type": "error", "code": exc.code,
                                  "message": speech_error_message(exc.code)}, ensure_ascii=False) + "\n"
            except (asyncio.CancelledError, GeneratorExit):
                terminal, error_code = "cancelled", "speech_cancelled"
                raise
            except Exception:
                terminal, error_code = "failed", "speech_generation_failed"
                yield json.dumps({"type": "error", "code": error_code,
                                  "message": speech_error_message(error_code)}, ensure_ascii=False) + "\n"
            finally:
                # Starlette may cancel the generator on disconnect. Give the
                # owned worker time to consume its cancel command and keep weights.
                with anyio.CancelScope(shield=True):
                    cleanup_failed = await close_speech_stream(iterator)
                    await audit_speech(principal, data.session_id, "speech.stream", {
                        **metadata, **recovery, "status": terminal, "chunks": chunks, "samples": samples,
                        "sample_rate": 24000, "duration_seconds": samples / 24000,
                        "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
                        **({"error_code": error_code} if error_code else {}),
                        **({"cleanup_failed": True} if cleanup_failed else {}),
                    })

        return StreamingResponse(pcm_lines(), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.get("/api/sessions/{session_id}/speech-events")
    async def speech_events(session_id: str, request: Request):
        return await runtime.recent_speech_events(identity(request), session_id)

    @app.post("/api/speech/playback-events", status_code=201)
    async def speech_playback_event(data: SpeechPlaybackInput, request: Request):
        principal = await speech_authorize(request, data.session_id)
        row = runtime.db.get("trace", data.speech_id, principal)
        if (row["session"] != data.session_id or row["agent"] != principal.agent_id
                or row["payload"].get("action") != "speech.translate"):
            raise LookupError("Speech preparation was not found in this session")
        count = row["payload"].get("metadata", {}).get("segment_count")
        if data.segment_count != count or data.segment_index is not None and data.segment_index > count:
            raise ValueError("Speech segment count does not match preparation")
        await audit_speech(principal, data.session_id, "speech.playback", {
            "phase": "playback", "observation_source": "browser_report", "speech_id": data.speech_id,
            "segment_count": data.segment_count, "status": data.status,
            **({"segment_index": data.segment_index} if data.segment_index is not None else {}),
            **({"error_code": data.error_code} if data.error_code else {}),
        })
        return {"accepted": True}

    @app.post("/api/speech/transcribe")
    async def transcribe_speech(
        request: Request,
        session_id: str = Query(max_length=128),
        language: Literal["auto", "zh", "ja", "en"] = "auto",
        chinese_script: Literal["original", "simplified"] = "original",
    ):
        await speech_authorize(request, session_id)
        raw = await request.body()
        if not raw or len(raw) > settings.audio_upload_max_bytes:
            raise ValueError("Audio exceeds size limit")
        result = await cancellable(
            request, speech.transcribe(raw, request.headers.get("content-type", ""), language=language)
        )
        from .core.safety import redact

        result["text"] = redact(result.get("text", ""), settings.key())
        if chinese_script == "simplified" and result.get("language") == "zh":
            result["text"] = simplified_chinese(result["text"])
        return result

    @app.post("/api/media", status_code=201)
    async def upload_media(
        request: Request,
        session_id: str = Query(max_length=128),
        filename: str = Query(max_length=240),
    ):
        service = media_service()
        principal = await speech_authorize(request, session_id)
        raw = await request.body()
        if not raw or len(raw) > settings.media_upload_max_bytes:
            raise ValueError("Attachment exceeds size limit")
        return await asyncio.to_thread(
            service.upload, principal, session_id, filename, request.headers.get("content-type", ""), raw
        )

    @app.delete("/api/media/{attachment_id}")
    async def delete_media(attachment_id: str, request: Request, session_id: str = Query(max_length=128)):
        await asyncio.to_thread(media_service().delete, identity(request), session_id, attachment_id)
        return {"deleted": True, "attachment_id": attachment_id}

    @app.get("/health")
    async def health():
        return {"status": "alive", "version": __version__, "service": "project-amadeus"}

    @app.get("/ready")
    async def ready(request: Request):
        identity(request).require("chat:read")
        return {"runtime": await runtime.ready(), "knowledge": await knowledge.ready()}

    @app.get("/api/config")
    async def public_config(request: Request):
        principal = identity(request)
        can_manage_mobile = devices is not None and bool(principal.scopes & {"*", "mobile:manage"})
        return {
            "model": settings.model,
            "version": __version__,
            "provider_configured": bool(settings.key()),
            "provider": settings.llm_provider,
            **search_capabilities(),
            "multimodal": {
                "images": True,
                "documents": True,
                "max_attachments": 8,
                "max_upload_bytes": settings.media_upload_max_bytes,
            },
            "speech": speech.status(),
            "mobile": {
                "paired": bool(getattr(request.state, "device_id", None)),
                "manage": can_manage_mobile,
                **({"origins": settings.mobile_endpoints} if can_manage_mobile else {}),
            },
            "identity": {
                "tenant": principal.tenant_id,
                "user": principal.user_id,
                "agent": principal.agent_id,
                "system": principal.system_id,
            },
            "retention_days": settings.retention_days,
            "mcp_endpoint": "/mcp",
            "notice": "非官方同人科研助手；不是现实中的牧濑红莉栖。游戏设定不构成科学证据。",
        }

    @app.get("/api/settings/llm")
    async def read_model_settings(request: Request):
        identity(request).require("settings:read")
        return {**model_settings.public(), **search_capabilities()}

    @app.put("/api/settings/llm")
    async def save_model_settings(data: LLMSettingsInput, request: Request):
        identity(request).require("settings:write")
        result = await model_settings.save(data.model_dump(exclude_none=True))
        return {**result, **search_capabilities()}

    @app.post("/api/settings/llm/test")
    async def test_model_settings(data: LLMSettingsInput, request: Request):
        identity(request).require("settings:write")
        payload = data.model_dump(exclude_none=True)
        try:
            return await cancellable(request, model_settings.test(payload))
        except ProviderError as exc:
            from .providers.errors import model_error_message

            message = model_error_message(exc.code, data.provider) or "模型连接测试未成功，请检查 API Host、模型名称和服务状态。"
            return JSONResponse({"error": message, "code": exc.code}, status_code=503)

    @app.get("/api/settings/search")
    async def read_search_settings(request: Request):
        identity(request).require("settings:read")
        return {**external_search.public(), **search_capabilities()}

    @app.put("/api/settings/search")
    async def save_search_settings(data: SearchSettingsInput, request: Request):
        identity(request).require("settings:write")
        async with model_settings.lock:
            if model_settings.busy():
                raise SearchConfigBusy("模型仍在生成回答或准备语音，请等待完成或停止后再保存搜索配置。")
            runtime._model_config_updating = True
            if model_settings.proxy is not None:
                model_settings.proxy.updating = True
            try:
                result = await external_search.save(data.model_dump(exclude_none=True))
            finally:
                runtime._model_config_updating = False
                if model_settings.proxy is not None:
                    model_settings.proxy.updating = False
        return {**result, **search_capabilities()}

    @app.post("/api/settings/search/test")
    async def test_search_settings(data: SearchSettingsInput, request: Request):
        identity(request).require("settings:write")
        return await cancellable(request, external_search.test(data.model_dump(exclude_none=True)))

    @app.get("/api/settings/prompt")
    async def read_prompt_settings(request: Request):
        return await runtime.prompt_settings(identity(request))

    @app.put("/api/settings/prompt")
    async def save_prompt_settings(data: PromptSettingsInput, request: Request):
        return await runtime.update_prompt_settings(identity(request), data.mode, data.prompt)

    @app.post("/api/shutdown")
    async def shutdown(request: Request):
        identity(request).require("admin")
        callback = getattr(app.state, "request_shutdown", None)
        if callback is None:
            return JSONResponse(
                {"error": "Service is managed by an external process supervisor"}, status_code=409
            )
        asyncio.get_running_loop().call_later(0.2, callback)
        return {"status": "stopping"}

    @app.get("/api/sessions")
    async def sessions(request: Request, include_archived: bool = Query(default=False)):
        return await runtime.list_sessions(identity(request), include_archived=include_archived)

    @app.post("/api/sessions", status_code=201)
    async def create_session(data: SessionInput, request: Request):
        return await runtime.create_session(identity(request), data.model_dump())

    @app.post("/api/sessions/generate-titles")
    async def generate_session_titles(request: Request):
        return await runtime.generate_titles(identity(request))

    @app.post("/api/sessions/{session_id}/title")
    async def generate_session_title(session_id: str, request: Request):
        return await runtime.generate_session_title(identity(request), session_id)

    @app.get("/api/sessions/{session_id}")
    async def session(session_id: str, request: Request):
        return await runtime.get_session(identity(request), session_id)

    @app.patch("/api/sessions/{session_id}")
    async def update_session(session_id: str, data: SessionModeInput, request: Request):
        return await runtime.update_session(identity(request), session_id, data.model_dump())

    @app.patch("/api/sessions/{session_id}/metadata")
    async def update_session_metadata(session_id: str, data: SessionMetadataInput, request: Request):
        return await runtime.update_session_metadata(
            identity(request), session_id, data.model_dump(exclude_none=True)
        )

    @app.get("/api/sessions/{session_id}/notes")
    async def session_notes(session_id: str, request: Request):
        return await runtime.list_session_notes(identity(request), session_id)

    @app.post("/api/sessions/{session_id}/notes", status_code=201)
    async def remember_session(session_id: str, data: SessionNoteInput, request: Request):
        return await runtime.remember_session(identity(request), session_id, data.note)

    @app.get("/api/session-notes")
    async def all_session_notes(request: Request):
        return await runtime.list_session_notes(identity(request))

    @app.delete("/api/session-notes/{note_id}")
    async def delete_session_note(note_id: str, request: Request):
        return await runtime.delete_session_note(identity(request), note_id)

    @app.delete("/api/sessions/{session_id}")
    async def delete_session(session_id: str, request: Request):
        if hasattr(runtime, "db"):
            await asyncio.to_thread(media_service().delete_session, identity(request), session_id)
        return await runtime.delete_session(identity(request), session_id)

    @app.post("/api/sessions/{session_id}/chat")
    async def chat(session_id: str, data: ChatInput, request: Request):
        from .channel_messages import ChannelMessage, open_message

        principal = identity(request)
        options: dict[str, Any] = {}
        if data.phone_tools or data.phone_screen:
            device_id = getattr(request.state, "device_id", None)
            if not device_id:
                raise HTTPException(403, "手机工具需要已配对的 Android 客户端。")
            options["phone"] = PhoneTurn(phone_tools, device_id, regular=data.phone_tools, screen=data.phone_screen)
        if data.interaction:
            options["interaction"] = data.interaction
        else:
            if data.web_search:
                options["web_search"] = True
            if data.tool_mode != "off":
                options["tool_mode"] = data.tool_mode
            if data.executor is not None:
                options["executor"] = data.executor
        stream = await open_message(
            runtime, media_service, principal,
            ChannelMessage(session_id=session_id, text=data.message, attachment_ids=data.attachments),
            data.context_handles, **options,
        )

        async def events():
            try:
                async with aclosing(stream):
                    async for event in stream:
                        if await request.is_disconnected():
                            return
                        yield "data: " + json.dumps(event, ensure_ascii=False, default=str) + "\n\n"
            except asyncio.CancelledError:
                raise
            except Exception:
                yield 'data: {"type":"error","message":"本次生成未完成；请检查服务状态或重试。"}\n\n'

        return StreamingResponse(
            events(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"}
        )

    @app.post("/api/knowledge/search")
    async def search(data: SearchInput, request: Request):
        if data.task_id:
            await runtime.get_research(identity(request), data.task_id)
        return await knowledge.search(principal=identity(request), **data.model_dump())

    @app.post("/api/knowledge/ingest", status_code=201)
    async def ingest(data: IngestInput, request: Request):
        if data.metadata.get("task_id"):
            await runtime.get_research(identity(request), data.metadata["task_id"])
        return await knowledge.ingest(identity(request), data.text, data.metadata)

    @app.post("/api/knowledge/index/publish")
    async def publish_index(data: PublishInput, request: Request):
        identity(request).require("admin")
        return await knowledge.publish(identity(request), data.manifest_path)

    @app.post("/api/knowledge/index/rollback")
    async def rollback_index(request: Request):
        identity(request).require("admin")
        return await knowledge.rollback(identity(request))

    @app.get("/api/knowledge/sources")
    async def knowledge_sources(request: Request, task_id: str | None = None):
        if task_id:
            await runtime.get_research(identity(request), task_id)
        return await knowledge.list_sources(identity(request), task_id=task_id)

    @app.delete("/api/knowledge/sources/{source_id}")
    async def delete_source(source_id: str, request: Request, task_id: str | None = None):
        if task_id:
            await runtime.get_research(identity(request), task_id)
        return await knowledge.delete_source(identity(request), source_id, task_id=task_id)

    @app.get("/api/knowledge/chunks/{chunk_id}")
    async def chunk(chunk_id: str, request: Request, task_id: str | None = None):
        if task_id:
            await runtime.get_research(identity(request), task_id)
        return await knowledge.get_chunk(identity(request), chunk_id, task_id=task_id)

    @app.post("/api/research", status_code=201)
    async def create_research(data: ResearchInput, request: Request):
        if data.acceptance_level is not None:
            return await runtime.create_research(identity(request), data.objective, data.workflow,
                                                 acceptance_level=data.acceptance_level)
        return await runtime.create_research(identity(request), data.objective, data.workflow)

    @app.get("/api/research")
    async def research_list(request: Request):
        return await runtime.list_research(identity(request))

    @app.get("/api/research/{task_id}")
    async def research(task_id: str, request: Request):
        return await runtime.get_research(identity(request), task_id)

    @app.post("/api/research/{task_id}/action")
    async def research_action(task_id: str, data: ActionInput, request: Request):
        return await runtime.research_action(identity(request), task_id, data.action, data.changes)

    @app.post("/api/research/{task_id}/synthesize")
    async def synthesize(task_id: str, data: SynthesizeInput, request: Request):
        if data.acceptance_level is not None:
            return await runtime.synthesize(identity(request), task_id, data.context_handles,
                                             web_search=data.web_search, acceptance_level=data.acceptance_level)
        if data.web_search:
            return await runtime.synthesize(identity(request), task_id, data.context_handles, web_search=True)
        return await runtime.synthesize(identity(request), task_id, data.context_handles)

    @app.get("/api/research/{task_id}/export")
    async def export_research(task_id: str, request: Request,
                              format: Literal["markdown", "html", "json"] = "markdown"):
        result = await runtime.get_research(identity(request), task_id)
        if format == "json":
            return JSONResponse(
                result, headers={"Content-Disposition": 'attachment; filename="amadeus-research.json"'}
            )
        if result.get("status") != "completed":
            raise HTTPException(status_code=409, detail="科研任务尚未完成，不能导出为综述；可导出 JSON 查看诊断。")
        from .core.research_export import research_html, research_markdown

        if format == "html":
            return Response(research_html(result), media_type="text/html; charset=utf-8",
                            headers={"Content-Disposition": 'attachment; filename="amadeus-review.html"'})
        return Response(research_markdown(result), media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="amadeus-review.md"'})

    @app.post("/api/contexts", status_code=201)
    async def submit_context(payload: dict[str, Any], request: Request):
        return await runtime.submit_context(identity(request), payload)

    @app.get("/api/contexts")
    async def contexts(task_id: str, request: Request):
        return await runtime.list_contexts(identity(request), task_id)

    @app.get("/api/contexts/{handle}")
    async def context_status(handle: str, task_id: str, request: Request):
        return await runtime.context_status(identity(request), handle, task_id)

    @app.delete("/api/contexts/{handle}")
    async def revoke(handle: str, task_id: str, request: Request):
        return await runtime.revoke_context(identity(request), handle, task_id)

    @app.get("/api/character-memory")
    async def character_memory_status(request: Request):
        return await runtime.character_memory_status(identity(request))

    @app.put("/api/character-memory")
    async def configure_character_memory(data: CharacterMemorySettingsInput, request: Request):
        return await runtime.configure_character_memory(identity(request), data.enabled)

    @app.delete("/api/character-memory")
    async def clear_character_memory(request: Request):
        return await runtime.clear_character_memory(identity(request))

    @app.get("/api/memories")
    async def memories(request: Request):
        return await runtime.list_memories(identity(request))

    @app.post("/api/memories", status_code=201)
    async def save_memory(payload: dict[str, Any], request: Request):
        return await runtime.save_memory(identity(request), payload)

    @app.delete("/api/memories/{memory_id}")
    async def delete_memory(memory_id: str, request: Request):
        return await runtime.delete_memory(identity(request), memory_id)

    @app.get("/api/traces/{trace_id}")
    async def trace(trace_id: str, request: Request):
        try:
            return await runtime.get_trace(identity(request), trace_id)
        except LookupError:
            return await host.get_trace(identity(request), trace_id)

    @app.get("/api/tools")
    async def tools(request: Request):
        return await host.discover(identity(request))

    @app.get("/api/message-feed/sources")
    async def feed_sources(request: Request, task_id: str | None = None):
        return {"sources": await message_feed.list_sources(identity(request), task_id=task_id),
                "configuration_error": message_feed.configuration_error}

    @app.get("/api/message-feed/{source}")
    async def feed_get(source: str, request: Request, task_id: str | None = None):
        return await message_feed.get(identity(request), source, task_id=task_id)

    @app.post("/api/message-feed/{source}/refresh")
    async def feed_refresh(source: str, request: Request, task_id: str | None = None):
        return await message_feed.refresh(identity(request), source, task_id=task_id)

    @app.get("/api/message-feed/{source}/history")
    async def feed_history(source: str, request: Request, task_id: str | None = None,
                           limit: int = Query(default=20, ge=1, le=64)):
        return await message_feed.history(identity(request), source, task_id=task_id, limit=limit)

    @app.get("/api/settings/work-tools")
    async def work_tool_settings(request: Request):
        return await workbench.status(identity(request))

    @app.put("/api/settings/work-tools")
    async def configure_work_tools(data: WorkSettings, request: Request):
        return await workbench.configure(identity(request), data)

    @app.get("/api/work-tools/file")
    async def work_tool_file(request: Request, session_id: str = Query(min_length=1, max_length=128),
                             path: str = Query(min_length=1, max_length=4096)):
        """View a text file referenced by a DSH step; this is user-initiated, read-only."""
        principal = identity(request)
        session = await runtime.get_session(principal, session_id)
        principal.require("work:execute", session.get("task_id"))
        workspace = Path(getattr(getattr(workbench, "config", None), "workspace_root", settings.root))
        try:
            target = _resolve_view_path(path, workspace)
        except (OSError, ValueError, RuntimeError):
            raise ValueError("文件路径无效。") from None
        if not target.is_file() and "\\\\" in path:
            # JSON-rendered Windows paths arrive with doubled separators.
            try:
                target = _resolve_view_path(path.replace("\\\\", "\\"), workspace)
            except (OSError, ValueError, RuntimeError):
                pass
        if _private_view_path(target, settings):
            raise HTTPException(status_code=403, detail="该文件属于本机私有配置，不能在页面内查看。")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="文件不存在或不是普通文件。")
        try:
            size = target.stat().st_size
        except OSError:
            raise HTTPException(status_code=404, detail="文件无法读取。") from None
        if size > _VIEW_MAX_BYTES:
            return JSONResponse({"error": "文件超过 2 MB，未在页面内打开。", "code": "file_too_large"},
                                status_code=413)
        try:
            raw = await asyncio.to_thread(target.read_bytes)
        except OSError:
            raise HTTPException(status_code=404, detail="文件无法读取。") from None
        if b"\x00" in raw[:8192]:
            return JSONResponse({"error": "这是二进制文件，无法在页面内查看。", "code": "binary_file"},
                                status_code=415)
        sample = raw[:8192]
        controls = sum(1 for byte in sample if byte < 9 or 13 < byte < 32)
        if sample and controls / len(sample) > 0.1:
            return JSONResponse({"error": "这是二进制文件，无法在页面内查看。", "code": "binary_file"},
                                status_code=415)
        encoding = "utf-8"
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                text = raw.decode("gb18030")
                encoding = "gb18030"
            except UnicodeDecodeError:
                text = raw.decode("utf-8", errors="replace")
                encoding = "utf-8-replace"
        text = text.replace("\r\n", "\n")
        truncated = len(text) > _VIEW_MAX_CHARS
        if truncated:
            text = text[:_VIEW_MAX_CHARS]
        from .core.safety import digest, redact

        text = redact(text, settings.key())
        try:
            await runtime.record_trace(principal, "work.file_view", {
                "path_sha256": digest(str(target)), "name": target.name[:200],
                "size": size, "truncated": truncated, "encoding": encoding, "status": "ok",
            }, task_id=session.get("task_id"), session_id=session_id)
        except Exception:
            pass
        return {"path": str(target), "name": target.name, "size": size, "encoding": encoding,
                "truncated": truncated, "content": text}

    @app.post("/api/sessions/{session_id}/tool-approvals/{request_id}")
    async def decide_tool(session_id: str, request_id: str, data: ToolDecisionInput, request: Request):
        principal = identity(request)
        await runtime.get_session(principal, session_id)
        return await workbench.decide(principal, session_id, request_id, data.approved)

    @app.post("/api/tools/call")
    async def call_tool(data: ToolInput, request: Request):
        principal = identity(request)
        await runtime.get_research(principal, data.task_id)
        return await host.call(principal, **data.model_dump())

    @app.post("/api/tools/approve")
    async def approve_tool(data: ApprovalInput, request: Request):
        principal = identity(request)
        principal.require("admin", data.task_id)
        await runtime.get_research(principal, data.task_id)
        return await host.approve(principal, **data.model_dump(exclude={"approval"}))

    @app.post("/api/tools/resource")
    async def read_resource(data: ResourceInput, request: Request):
        principal = identity(request)
        await runtime.get_research(principal, data.task_id)
        return await host.read_resource(principal, **data.model_dump())

    @app.post("/api/tools/prompt")
    async def get_prompt(data: PromptInput, request: Request):
        principal = identity(request)
        await runtime.get_research(principal, data.task_id)
        return await host.get_prompt(principal, **data.model_dump())

    if mcp_app is not None:
        app.mount("/mcp", mcp_app)
    return app
