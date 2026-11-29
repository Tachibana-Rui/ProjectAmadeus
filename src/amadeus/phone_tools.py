"""MCP tool calls relayed to the paired phone that opened the chat turn."""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal

from fastapi import HTTPException
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class AlarmInput(ToolInput):
    hour: int = Field(ge=0, le=23)
    minute: int = Field(ge=0, le=59)
    label: str = Field(default="", max_length=80)


class CalendarListInput(ToolInput):
    days: int = Field(default=7, ge=1, le=30)


class CalendarUpdateInput(ToolInput):
    event_id: int = Field(ge=1, le=2**53 - 1)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    start_ms: int | None = Field(default=None, ge=0, le=253402300799999)
    end_ms: int | None = Field(default=None, ge=0, le=253402300799999)

    @model_validator(mode="after")
    def changes(self) -> CalendarUpdateInput:
        if self.title is None and self.start_ms is None and self.end_ms is None:
            raise ValueError("Provide a title or time change")
        if (self.start_ms is None) != (self.end_ms is None):
            raise ValueError("Provide both start_ms and end_ms")
        if self.start_ms is not None and self.end_ms <= self.start_ms:
            raise ValueError("The event must end after it starts")
        return self


class SmsInput(ToolInput):
    limit: int = Field(default=4, ge=1, le=8)
    sender: str = Field(default="", max_length=80)


class CallLogInput(ToolInput):
    limit: int = Field(default=4, ge=1, le=8)
    type: Literal["all", "incoming", "outgoing", "missed"] = "all"


class NotificationsInput(ToolInput):
    limit: int = Field(default=4, ge=1, le=8)
    package: str = Field(default="", max_length=160, pattern=r"^[a-zA-Z0-9_.]*$")


class ScreenOpenInput(ToolInput):
    app_hint: str = Field(default="", max_length=80)


class ScreenStepInput(ToolInput):
    action: Literal["observe", "tap", "swipe", "text", "back"]
    frame: str | None = Field(default=None, pattern=r"^[0-9a-f-]{36}$")
    x: int | None = Field(default=None, ge=0, le=999)
    y: int | None = Field(default=None, ge=0, le=999)
    x2: int | None = Field(default=None, ge=0, le=999)
    y2: int | None = Field(default=None, ge=0, le=999)
    text: str | None = Field(default=None, min_length=1, max_length=300)

    @model_validator(mode="after")
    def valid_action(self) -> ScreenStepInput:
        required = {
            "observe": set(), "tap": {"frame", "x", "y"},
            "swipe": {"frame", "x", "y", "x2", "y2"},
            "text": {"frame", "text"}, "back": {"frame"},
        }
        supplied = self.model_dump(exclude_none=True).keys() - {"action"}
        if supplied != required[self.action]:
            raise ValueError("Arguments must match the selected screen action")
        return self


TOOLS = {
    "phone_set_alarm": (AlarmInput, "在用户当前的 Android 手机发起新增系统闹钟。hour/minute 为手机当地时间。"),
    "phone_list_calendar": (CalendarListInput, "读取手机接下来几天的日程。返回 event_id 和毫秒时间戳。"),
    "phone_update_calendar": (CalendarUpdateInput, "修改用户指定的单次日程。先用 phone_list_calendar 找到准确 event_id，不猜 ID。"
                              "调整时间时同时提供 start_ms 与 end_ms，均为 Unix 毫秒。"),
    "phone_read_sms": (SmsInput, "用户要求时读取手机最近的收件短信。可按发件人号码筛选。"),
    "phone_read_call_log": (CallLogInput, "用户要求时读取手机最近的系统通话记录，包含号码、时间、类型与时长。"
                                        "可按来电、去电或未接筛选。"),
    "phone_list_notifications": (NotificationsInput, "用户要求时读取手机尚未清除的应用通知。可按 Android 包名筛选。"),
}
SCREEN_TOOLS = {
    "phone_screen_open": (ScreenOpenInput, "请用户在手机上选择本轮要操作的 App。app_hint 只是显示给用户的建议。返回 App 窗口截图与 frame。"),
    "phone_screen_step": (ScreenStepInput,
        "在已选 App 观察或执行一步并返回新截图。observe 刷新画面。其他操作必须带最新 frame。"
        "tap 和 swipe 的坐标按截图宽高归一化为 0–999，x 向右、y 向下。"
        "text 替换当前聚焦的可编辑字段，back 在 App 内返回。"),
}


class TextContent(ToolInput):
    type: Literal["text"]
    text: str = Field(max_length=9500)


class ImageContent(ToolInput):
    type: Literal["image"]
    mimeType: Literal["image/jpeg"]
    data: str = Field(min_length=4, max_length=204800)

    @field_validator("data")
    @classmethod
    def jpeg(cls, value: str) -> str:
        try:
            raw = base64.b64decode(value, validate=True)
            with Image.open(io.BytesIO(raw), formats=("JPEG",)) as picture:
                if not 1 <= max(picture.size) <= 1280:
                    raise ValueError("Invalid screen image dimensions")
                picture.verify()
        except (binascii.Error, OSError, Image.DecompressionBombError) as exc:
            raise ValueError("Invalid screen image") from exc
        return value


class ToolResult(ToolInput):
    content: list[TextContent | ImageContent] = Field(min_length=1, max_length=2)
    isError: bool = False

    @model_validator(mode="after")
    def content_order(self) -> ToolResult:
        if not isinstance(self.content[0], TextContent) or (
            len(self.content) == 2 and (self.isError or not isinstance(self.content[1], ImageContent))
        ):
            raise ValueError("Expected text followed by an optional screenshot")
        return self

    @property
    def text(self) -> str:
        return self.content[0].text if isinstance(self.content[0], TextContent) else ""

    @property
    def screenshot(self) -> str | None:
        if len(self.content) == 2 and isinstance(self.content[1], ImageContent):
            return "data:image/jpeg;base64," + self.content[1].data
        return None


class ToolResponse(ToolInput):
    jsonrpc: Literal["2.0"]
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{22}$")
    result: ToolResult


@dataclass
class PhoneTools:
    pending: dict[str, tuple[str, bool, asyncio.Future[ToolResult]]] = field(default_factory=dict)

    def resolve(self, device_id: str, response: ToolResponse) -> None:
        entry = self.pending.get(response.id)
        if entry is None or entry[0] != device_id or entry[2].done():
            raise HTTPException(404, "手机工具调用已结束。")
        if len(response.result.content) == 2 and not entry[1]:
            raise HTTPException(422, "该手机工具不接收截图。")
        entry[2].set_result(response.result)

    def disconnect(self, device_id: str) -> None:
        for owner, _, future in self.pending.values():
            if owner == device_id and not future.done():
                future.set_result(ToolResult(content=[TextContent(type="text", text="手机已断开。")], isError=True))


@dataclass(frozen=True)
class PhoneTurn:
    tools: PhoneTools
    device_id: str
    regular: bool = True
    screen: bool = False
    screen_turn: str = field(default_factory=lambda: secrets.token_urlsafe(16))

    @property
    def available_tools(self) -> dict:
        return {**(TOOLS if self.regular else {}), **(SCREEN_TOOLS if self.screen else {})}

    def catalog(self) -> dict:
        return {
            name: {"kind": "phone", "function": {"type": "function", "function": {
                "name": name, "description": description, "parameters": model.model_json_schema(),
            }}}
            for name, (model, description) in self.available_tools.items()
        }

    @asynccontextmanager
    async def call(self, name: str, arguments: dict) -> AsyncIterator[tuple[dict, asyncio.Future[ToolResult]]]:
        data = self.available_tools[name][0].model_validate(arguments).model_dump(exclude_none=True)
        call_id = secrets.token_urlsafe(16)
        response = asyncio.get_running_loop().create_future()
        screen_call = name in SCREEN_TOOLS
        self.tools.pending[call_id] = (self.device_id, screen_call, response)
        try:
            yield {"jsonrpc": "2.0", "id": call_id, "method": "tools/call",
                   "params": {"name": name, "arguments": data,
                              **({"screen_turn": self.screen_turn} if screen_call else {})}}, response
        finally:
            self.tools.pending.pop(call_id, None)
            if not response.done():
                response.cancel()
