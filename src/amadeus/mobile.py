"""Opt-in device pairing and authenticated phone camera publishing."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import ipaddress
import json
import secrets
import socket
import sqlite3
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse
from PIL import Image, UnidentifiedImageError
from psutil import net_if_addrs, net_if_stats
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .config import Settings
from .contracts import LOCAL_PRINCIPAL
from .media import MediaService
from .phone_tools import PhoneTools, ToolResponse

COOKIE = "__Host-amadeus_mobile"
DEVICE_LIFETIME = 90 * 86400
PAIR_LIFETIME = 180
FRAME_BYTES = 180 * 1024
DEVICE_PRINCIPAL = LOCAL_PRINCIPAL.model_copy(update={"scopes": frozenset({
    "chat:read", "chat:write", "media:write", "settings:read", "knowledge:read",
    "memory:read", "research:read", "feed:read", "call:use",
})})


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class Devices:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS pairs (
                    id TEXT PRIMARY KEY, code_hash TEXT NOT NULL UNIQUE, expires INTEGER NOT NULL,
                    name TEXT, ticket_hash TEXT UNIQUE, state TEXT NOT NULL DEFAULT 'waiting', qr_hash TEXT
                );
                CREATE TABLE IF NOT EXISTS devices (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
                    expires INTEGER NOT NULL
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            if "qr_hash" not in {row["name"] for row in db.execute("PRAGMA table_info(pairs)")}:
                db.execute("ALTER TABLE pairs ADD COLUMN qr_hash TEXT")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS pairs_qr_hash ON pairs(qr_hash)")
            if "network" not in {row["name"] for row in db.execute("PRAGMA table_info(devices)")}:
                db.execute("ALTER TABLE devices ADD COLUMN network TEXT")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def start(self) -> dict[str, Any]:
        pair_id, qr = secrets.token_urlsafe(16), secrets.token_urlsafe(24)
        code = f"{secrets.randbelow(10000):04d}"
        expires = int(time.time()) + PAIR_LIFETIME
        with self.connect() as db:
            db.execute("DELETE FROM pairs WHERE expires <= ?", (int(time.time()),))
            if db.execute("SELECT COUNT(*) FROM pairs").fetchone()[0] >= 32:
                raise HTTPException(429, "配对请求过多，请等已有配对过期。")
            while db.execute("SELECT 1 FROM pairs WHERE code_hash=?", (digest(code),)).fetchone():
                code = f"{secrets.randbelow(10000):04d}"
            db.execute("INSERT INTO pairs(id, code_hash, expires, qr_hash) VALUES(?, ?, ?, ?)",
                       (pair_id, digest(code), expires, digest(qr)))
        return {"pair_id": pair_id, "code": code, "expires_at": expires, "qr": qr}

    def claim(self, credential: str, name: str, *, scanned: bool) -> str:
        ticket = secrets.token_urlsafe(32)
        column = "qr_hash" if scanned else "code_hash"
        state = "approved" if scanned else "pending"
        with self.connect() as db:
            changed = db.execute(f"""
                UPDATE pairs SET name=?, ticket_hash=?, state=?, qr_hash=NULL
                WHERE {column}=? AND state='waiting' AND expires>?
            """, (name, digest(ticket), state, digest(credential), int(time.time())))
            if not changed.rowcount:
                raise HTTPException(404, "配对码或二维码无效、已使用或已过期。")
        return ticket

    def status(self, pair_id: str) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute("SELECT name, state, expires FROM pairs WHERE id=?", (pair_id,)).fetchone()
            if row is None or row["expires"] <= time.time():
                return {"state": "expired"}
            return dict(row)

    def decide(self, pair_id: str, approved: bool) -> None:
        with self.connect() as db:
            changed = db.execute("""
                UPDATE pairs SET state=? WHERE id=? AND expires>?
                AND (state='pending' OR (? AND state IN ('waiting','approved')))
            """, ("approved" if approved else "denied", pair_id, int(time.time()), not approved))
            if not changed.rowcount:
                raise HTTPException(409, "没有待确认的配对。")

    def complete(self, ticket: str) -> tuple[str, str | None]:
        now = int(time.time())
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM pairs WHERE ticket_hash=?", (digest(ticket),)).fetchone()
            if row is None or row["expires"] <= now:
                return "expired", None
            if row["state"] != "approved":
                return row["state"], None
            token = secrets.token_urlsafe(32)
            db.execute("INSERT INTO devices(id, name, token_hash, expires) VALUES(?, ?, ?, ?)",
                       (row["id"], row["name"], digest(token), now + DEVICE_LIFETIME))
            db.execute("UPDATE pairs SET state='completed', ticket_hash=NULL WHERE id=?", (row["id"],))
            db.execute("DELETE FROM devices WHERE expires<=?", (now,))
        return "completed", token

    def authenticate(self, token: str) -> str | None:
        if len(token) != 43 or not token.isascii():
            return None
        with self.connect() as db:
            row = db.execute("SELECT id FROM devices WHERE token_hash=? AND expires>?",
                             (digest(token), int(time.time()))).fetchone()
        return row["id"] if row else None

    def list(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute("SELECT id, name, expires, network FROM devices WHERE expires>? ORDER BY expires DESC",
                              (int(time.time()),)).fetchall()
            return [{**dict(row), "network": json.loads(row["network"])} if row["network"]
                    else {key: row[key] for key in ("id", "name", "expires")} for row in rows]

    def network(self, device_id: str) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute("SELECT name, network FROM devices WHERE id=? AND expires>?",
                             (device_id, int(time.time()))).fetchone()
        if row is None:
            raise HTTPException(401, "设备已断开。")
        return json.loads(row["network"]) if row["network"] else {"hostname": row["name"], "interfaces": []}

    def set_network(self, device_id: str, report: NetworkReport) -> None:
        with self.connect() as db:
            db.execute("UPDATE devices SET network=? WHERE id=? AND expires>?",
                       (report.model_dump_json(), device_id, int(time.time())))

    def revoke(self, device_id: str) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM devices WHERE id=?", (device_id,))


@dataclass(slots=True)
class Frame:
    index: int
    captured: float
    jpeg: bytes


@dataclass(slots=True)
class Call:
    id: str
    device_id: str
    session_id: str
    video: bool
    expires: float
    version: int = 0
    camera_revision: int = 0
    latest: Frame | None = None
    samples: deque[Frame] = field(default_factory=lambda: deque(maxlen=3))

    def set_video(self, enabled: bool) -> None:
        if self.video != enabled:
            self.camera_revision += 1
        self.video = enabled
        if not enabled:
            self.latest = None
            self.samples.clear()

    def publish(self, jpeg: bytes) -> None:
        now = time.monotonic()
        self.version += 1
        self.latest = Frame(self.version, now, jpeg)
        if not self.samples or now - self.samples[-1].captured >= 1.0:
            self.samples.append(self.latest)

    def vision_frames(self) -> list[Frame]:
        now = time.monotonic()
        if not self.video or self.latest is None or now - self.latest.captured > 3:
            return []
        frames = [frame for frame in self.samples if now - frame.captured <= 6 and
                  self.latest.captured - frame.captured >= 0.6]
        return [*frames[-2:], self.latest]


class Calls:
    """Transient camera frames only. Conversation history uses the existing store."""

    def __init__(self) -> None:
        self.active: dict[str, Call] = {}

    def prune(self) -> None:
        now = time.monotonic()
        for key, call in list(self.active.items()):
            if call.expires <= now:
                del self.active[key]

    def start(self, device_id: str, session_id: str, video: bool) -> Call:
        self.prune()
        self.remove_device(device_id)
        if len(self.active) >= 16:
            raise HTTPException(429, "同时进行的通话过多。")
        call = Call(secrets.token_urlsafe(16), device_id, session_id, video, time.monotonic() + 45)
        self.active[call.id] = call
        return call

    def find(self, call_id: str, device_id: str | None = None) -> Call:
        self.prune()
        call = self.active.get(call_id)
        if call is None or (device_id is not None and call.device_id != device_id):
            raise HTTPException(404, "通话已结束或不存在。")
        return call

    def remove_device(self, device_id: str) -> None:
        for key, call in list(self.active.items()):
            if call.device_id == device_id:
                del self.active[key]

    @asynccontextmanager
    async def running(self):
        async def cleanup():
            while True:
                await asyncio.sleep(10)
                self.prune()

        task = asyncio.create_task(cleanup())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.active.clear()


class PairInput(BaseModel):
    origin: str | None = Field(default=None, max_length=300)


class ClaimInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str | None = Field(default=None, pattern=r"^[0-9]{4}$")
    qr: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{32}$")
    name: str = Field(min_length=1, max_length=80)

    @model_validator(mode="after")
    def require_one_credential(self) -> ClaimInput:
        if (self.qr is None) == (self.code is None):
            raise ValueError("Provide exactly one pairing credential")
        return self


class TicketInput(BaseModel):
    ticket: str = Field(pattern=r"^[a-zA-Z0-9_-]{43}$")


class PairDecision(BaseModel):
    approved: bool


class CallInput(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    video: bool = False


class CameraInput(BaseModel):
    video: bool | None = None


class NetworkInterface(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=200)
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = Field(max_length=24)


class NetworkReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hostname: str = Field(max_length=128)
    interfaces: list[NetworkInterface] = Field(max_length=8)


def server_network(authority: str | None = None, peer: str | None = None) -> dict[str, Any]:
    preferred = set()
    try:
        ip = ipaddress.ip_address(authority or "")
        if not ip.is_loopback:
            preferred.add(ip)
    except ValueError:
        pass
    if not preferred:
        try:
            ip = ipaddress.ip_address(peer or "")
            if not ip.is_loopback and not ip.is_link_local:
                with socket.socket(socket.AF_INET6 if ip.version == 6 else socket.AF_INET, socket.SOCK_DGRAM) as route:
                    route.connect((str(ip), 9))
                    preferred.add(ipaddress.ip_address(route.getsockname()[0].split("%")[0]))
        except (ValueError, OSError):
            pass
    interfaces = []
    try:
        stats = net_if_stats()
        for name, entries in net_if_addrs().items():
            if name in stats and not stats[name].isup:
                continue
            addresses = [ipaddress.ip_address(entry.address.split("%")[0]) for entry in entries
                         if entry.family in {socket.AF_INET, socket.AF_INET6}]
            addresses = [ip for ip in addresses if not (ip.is_loopback or ip.is_unspecified or ip.is_link_local)]
            if addresses:
                interfaces.append({"name": name, "addresses": [str(ip) for ip in sorted(
                    set(addresses), key=lambda ip: (ip.version, int(ip)))]})
    except (OSError, ValueError):
        pass
    matching = [interface for interface in interfaces if preferred.intersection(
        ipaddress.ip_address(ip) for ip in interface["addresses"])]
    return {"hostname": socket.gethostname(), "interfaces": matching or interfaces}


def clean_frame(raw: bytes) -> bytes:
    try:
        with Image.open(io.BytesIO(raw), formats=["JPEG"]) as img:
            if max(img.size) > 640:
                raise ValueError("摄像头画面分辨率过大。")
            output = io.BytesIO()
            img.convert("RGB").save(output, format="JPEG", quality=80)
            return output.getvalue()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("摄像头画面必须是 JPEG。") from exc


def pairing_png(url: str) -> str:
    from qrcode import QRCode

    qr = QRCode(box_size=6, border=4)
    qr.add_data(url)
    output = io.BytesIO()
    qr.make_image().save(output)
    return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def register_mobile(
    settings: Settings, static: Path, devices: Devices, calls: Calls,
    runtime: Any, media: Callable[[], MediaService], phone_tools: PhoneTools,
) -> APIRouter:
    router = APIRouter()
    manual_claims: deque[float] = deque()

    def manager(request: Request) -> None:
        request.state.principal.require("mobile:manage")

    def device(request: Request) -> str:
        request.state.principal.require("call:use")
        if not (device_id := getattr(request.state, "device_id", None)):
            raise HTTPException(403, "此操作需要已配对的手机。")
        return device_id

    async def revoke(device_id: str):
        await asyncio.to_thread(devices.revoke, device_id)
        calls.remove_device(device_id)
        phone_tools.disconnect(device_id)

    @router.get("/mobile", include_in_schema=False)
    async def pairing_page():
        return FileResponse(static / "mobile.html")

    @router.post("/api/mobile/pair")
    async def start_pair(request: Request, data: PairInput | None = None):
        manager(request)
        origins = settings.mobile_endpoints
        origin = data.origin if data and data.origin else origins[0]
        if origin not in origins:
            raise HTTPException(400, "请选择已配置的手机连接地址。")
        pair = await asyncio.to_thread(devices.start)
        url = origin + "/mobile#pair=" + pair.pop("qr")
        return {**pair, "origin": origin, "qr_url": url, "qr_png": await asyncio.to_thread(pairing_png, url)}

    @router.get("/api/mobile/pair/{pair_id}")
    async def pair_status(request: Request, pair_id: str):
        manager(request)
        return await asyncio.to_thread(devices.status, pair_id)

    @router.patch("/api/mobile/pair/{pair_id}", status_code=204)
    async def decide_pair(request: Request, pair_id: str, data: PairDecision):
        manager(request)
        await asyncio.to_thread(devices.decide, pair_id, data.approved)

    @router.post("/api/mobile/claim")
    async def claim(data: ClaimInput):
        name = " ".join(data.name.split())
        if not name:
            raise ValueError("请输入设备名称。")
        if data.qr is not None:
            return {"ticket": await asyncio.to_thread(devices.claim, data.qr, name, scanned=True)}
        now = time.monotonic()
        while manual_claims and manual_claims[0] <= now - 60:
            manual_claims.popleft()
        if len(manual_claims) >= 25:
            raise HTTPException(429, "手动配对尝试过多，请稍后再试或扫描二维码。")
        manual_claims.append(now)
        return {"ticket": await asyncio.to_thread(devices.claim, data.code or "", name, scanned=False)}

    @router.post("/api/mobile/complete")
    async def complete(data: TicketInput, response: Response):
        state, token = await asyncio.to_thread(devices.complete, data.ticket)
        if token:
            response.set_cookie(COOKIE, token, max_age=DEVICE_LIFETIME, secure=True,
                                httponly=True, samesite="strict")
        return {"state": state}

    @router.get("/api/mobile/status")
    async def mobile_status(request: Request):
        return {"paired": bool(getattr(request.state, "device_id", None))}

    @router.get("/api/mobile/connection")
    async def mobile_connection(request: Request):
        device_id = device(request)
        peer = request.client.host if request.client else None
        local, server = await asyncio.gather(asyncio.to_thread(devices.network, device_id),
                                             asyncio.to_thread(server_network, request.url.hostname, peer))
        return {"connected": True, "server_name": server["hostname"], "client_ip": peer,
                "local": local, "server": server}

    @router.put("/api/mobile/connection", status_code=204)
    async def report_network(request: Request, report: NetworkReport):
        await asyncio.to_thread(devices.set_network, device(request), report)

    @router.get("/api/mobile/network")
    async def mobile_server_network(request: Request):
        manager(request)
        return await asyncio.to_thread(server_network)

    @router.post("/api/mobile/tools/result", status_code=204)
    async def phone_tool_result(request: Request, data: ToolResponse):
        phone_tools.resolve(device(request), data)

    @router.delete("/api/mobile/connection", status_code=204)
    async def disconnect_mobile(request: Request, response: Response):
        await revoke(device(request))
        response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")

    @router.get("/api/mobile/devices")
    async def list_devices(request: Request):
        manager(request)
        return await asyncio.to_thread(devices.list)

    @router.delete("/api/mobile/devices/{device_id}", status_code=204)
    async def revoke_device(request: Request, device_id: str):
        manager(request)
        await revoke(device_id)

    @router.post("/api/mobile/calls", status_code=201)
    async def start_call(request: Request, data: CallInput):
        device_id = device(request)
        session = await runtime.get_session(request.state.principal, data.session_id)
        request.state.principal.require("chat:write", session.get("task_id"))
        call = calls.start(device_id, data.session_id, data.video)
        return {"id": call.id}

    @router.patch("/api/mobile/calls/{call_id}", status_code=204)
    async def heartbeat(request: Request, call_id: str, data: CameraInput):
        call = calls.find(call_id, device(request))
        call.expires = time.monotonic() + 45
        if data.video is not None:
            call.set_video(data.video)

    @router.delete("/api/mobile/calls/{call_id}", status_code=204)
    async def end_call(request: Request, call_id: str):
        call = calls.find(call_id, device(request))
        del calls.active[call.id]

    @router.get("/api/mobile/calls")
    async def watchable_calls(request: Request):
        manager(request)
        calls.prune()
        names = {row["id"]: row["name"] for row in await asyncio.to_thread(devices.list)}
        return [{"id": call.id, "name": names[call.device_id]} for call in calls.active.values()
                if call.video and call.device_id in names]

    @router.put("/api/mobile/calls/{call_id}/frame", status_code=204)
    async def publish(request: Request, call_id: str):
        device_id = device(request)
        call = calls.find(call_id, device_id)
        if not call.video:
            raise HTTPException(409, "摄像头已关闭。")
        if call.latest and time.monotonic() - call.latest.captured < 0.14:
            return
        revision = call.camera_revision
        body = await request.body()
        if not body or len(body) > FRAME_BYTES:
            raise HTTPException(413, "摄像头画面超出大小限制。")
        jpeg = await asyncio.to_thread(clean_frame, body)
        call = calls.find(call_id, device_id)
        if call.video and call.camera_revision == revision:
            call.publish(jpeg)

    @router.get("/api/mobile/calls/{call_id}/frame")
    async def watch_frame(request: Request, call_id: str, after: int = 0):
        manager(request)
        call = calls.find(call_id)
        frame = call.latest
        if not call.video or frame is None or time.monotonic() - frame.captured > 3:
            return Response(status_code=204, headers={"X-Camera": "off"})
        if frame.index <= after:
            return Response(status_code=204)
        return Response(frame.jpeg, media_type="image/jpeg", headers={"X-Frame": str(frame.index)})

    @router.post("/api/mobile/calls/{call_id}/vision")
    async def vision(request: Request, call_id: str):
        call = calls.find(call_id, device(request))
        frames = call.vision_frames()
        if not frames:
            return []
        principal = request.state.principal
        service = media()
        latest = frames[-1].captured

        def upload() -> list[dict[str, Any]]:
            stored = []
            try:
                for frame in frames:
                    ago = latest - frame.captured
                    stored.append(service.upload(principal, call.session_id, f"通话画面-{ago:.1f}秒前.jpg",
                                                 "image/jpeg", frame.jpeg))
            except Exception:
                for item in stored:
                    service.delete(principal, call.session_id, item["attachment_id"])
                raise
            return stored

        return await asyncio.to_thread(upload)

    return router
