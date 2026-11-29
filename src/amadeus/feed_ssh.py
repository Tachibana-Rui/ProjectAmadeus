"""Fixed read-only snapshots through an administrator's existing SSH identity.

Only the two reviewed programs below run remotely. Credentials are consumed on
the server and never returned to the assistant. No model-supplied command runs.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class SSHSnapshotOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ssh_target: str = Field(min_length=3, max_length=253)
    key_file: str = Field(min_length=1, max_length=2048)
    port: int = Field(default=22, ge=1, le=65535)
    snapshot: Literal["sd2_players", "network_stats"]

    @field_validator("ssh_target")
    @classmethod
    def target(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*@[A-Za-z0-9][A-Za-z0-9.-]*", value):
            raise ValueError("invalid_ssh_target")
        return value

    @field_validator("key_file")
    @classmethod
    def key(cls, value: str) -> str:
        if not Path(value).is_absolute():
            raise ValueError("absolute_key_path_required")
        return value


class SnapshotError(Exception):
    def __init__(self, kind: str):
        self.kind = kind
        super().__init__(kind)


# No shell text, URLs or paths from a chat/tool invocation enter these programs.
_SD2_PROGRAM = r'''
import http.cookiejar, json, pathlib, urllib.request, urllib.parse
origin = "https://www.rui-blog.link"
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), NoRedirect())
def request(path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(origin + "/rcon/api/" + path, data=data,
        headers={"Origin": origin, "Content-Type": "application/json"})
    with opener.open(req, timeout=8) as response:
        raw = response.read(512001)
    if len(raw) > 512000:
        raise ValueError("oversize")
    return json.loads(raw)
password_file = pathlib.Path.home() / "sd2-server" / "rcon-password"
if password_file.stat().st_size > 8192:
    raise ValueError("invalid_credentials_file")
request("login", {"password": password_file.read_text()})
bootstrap = request("bootstrap")
servers = bootstrap.get("servers") or [{"id": bootstrap.get("server_id", "default"), "label": "SD2"}]
if not isinstance(servers, list) or not 1 <= len(servers) <= 8:
    raise ValueError("invalid_servers")
result = []
for server in servers:
    if not isinstance(server, dict) or not isinstance(server.get("id"), str):
        raise ValueError("invalid_server")
    state = request("state?" + urllib.parse.urlencode({"server_id": server["id"]}))
    if not isinstance(state, dict) or type(state.get("connected")) is not bool:
        raise ValueError("invalid_state")
    if not state["connected"] or state.get("state_fresh") is False:
        raise ConnectionError("state_unavailable")
    if "state_fresh" in state and type(state["state_fresh"]) is not bool:
        raise ValueError("invalid_freshness")
    rows = state.get("players")
    if not isinstance(rows, list) or len(rows) > 256:
        raise ValueError("invalid_players")
    for p in rows:
        if (not isinstance(p, dict) or not isinstance(p.get("id"), (str, int))
                or not isinstance(p.get("name"), str) or type(p.get("is_ai")) is not bool):
            raise ValueError("invalid_player")
    players = [{"id": str(p.get("id", ""))[:64], "name": str(p.get("name", ""))[:120],
                "is_ai": p["is_ai"]} for p in rows]
    result.append({"server_id": server["id"], "name": server.get("label", server["id"]),
        "online_count": sum(not p["is_ai"] for p in players),
        "ai_count": sum(p["is_ai"] for p in players), "players": players})
print(json.dumps({"servers": result, "online_count": sum(s["online_count"] for s in result)}, ensure_ascii=True))
'''

_NETWORK_PROGRAM = r'''
import contextlib, http.cookiejar, ipaddress, json, pathlib, re, sqlite3, time, urllib.request, urllib.parse, urllib.error
from app.config import load_config
profile_deadline = time.monotonic() + 22
config = load_config("/app/config.yaml")
base = "http://127.0.0.1:" + str(config.server.port)
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), NoRedirect())
if config.auth.enabled:
    credentials = urllib.parse.urlencode({"username": config.auth.username, "password": config.auth.password}).encode()
    try:
        opener.open(urllib.request.Request(base + "/login", data=credentials), timeout=8).close()
    except urllib.error.HTTPError as error:
        if error.code != 303:
            raise
with opener.open(base + "/api/status", timeout=8) as response:
    raw = response.read(128001)
if len(raw) > 128000:
    raise ValueError("oversize")
state = json.loads(raw)
if not isinstance(state, dict) or any(not isinstance(state.get(k), dict) for k in ("connections", "totals", "budget", "collector")):
    raise ValueError("invalid_network_status")
def nonnegative(value):
    if type(value) is not int or not 0 <= value <= 9223372036854775807:
        raise ValueError("invalid_counter")
    return value
now = nonnegative(state.get("time"))
budget = state["budget"]
month = budget.get("month")
if not isinstance(month, str) or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month):
    raise ValueError("invalid_month")
local_now = time.localtime(now)
if month != time.strftime("%Y-%m", local_now):
    raise ValueError("month_boundary_changed")
month_start = int(time.mktime((local_now.tm_year, local_now.tm_mon, 1, 0, 0, 0, -1, -1, -1)))
in_bytes = nonnegative(budget.get("in_bytes"))
out_bytes = nonnegative(budget.get("out_bytes"))
total_bytes = nonnegative(budget.get("total_bytes"))
if total_bytes != in_bytes + out_bytes:
    raise ValueError("invalid_total")
updated_at = budget.get("updated_at")
if updated_at is not None:
    nonnegative(updated_at)
retention_days = config.collector.retention_days
if type(retention_days) is not int or not 1 <= retention_days <= 36500:
    raise ValueError("invalid_retention")
# /api/top enriches IP metadata and can write its cache or call external APIs.
# Reuse its fixed traffic_bucket aggregation with two enforced read-only guards.
# Never instantiate Database, whose constructor initializes/backfills tables.
def read_rankings():
    query_started_at = int(time.time())
    database_uri = pathlib.Path(config.database.path).resolve().as_uri() + "?mode=ro"
    deadline = min(time.monotonic() + 12, profile_deadline)
    try:
        with contextlib.closing(sqlite3.connect(database_uri, uri=True, timeout=2)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            db.execute("BEGIN")
            first_bucket = db.execute("SELECT MIN(bucket_start) FROM traffic_bucket").fetchone()[0]
            # Group base buckets only once; window functions calculate coverage
            # for all peers before the final bounded 10-row selection.
            rows = db.execute("""WITH peers AS (
                SELECT ip, SUM(in_bytes) AS in_bytes, SUM(out_bytes) AS out_bytes,
                    SUM(in_bytes + out_bytes) AS total_bytes,
                    MIN(bucket_start) AS first_bucket, MAX(bucket_start) AS last_bucket
                FROM traffic_bucket WHERE bucket_start >= ? AND bucket_start < ? GROUP BY ip)
                SELECT ip, in_bytes, out_bytes, total_bytes,
                    MIN(first_bucket) OVER (), MAX(last_bucket) OVER (),
                    SUM(in_bytes) OVER (), SUM(out_bytes) OVER (), COUNT(*) OVER ()
                FROM peers ORDER BY total_bytes DESC, ip ASC LIMIT 10""",
                (month_start, now + 1)).fetchall()
            coverage = rows[0][4:] if rows else (None, None, 0, 0, 0)
    except sqlite3.DatabaseError:
        if time.monotonic() >= deadline:
            raise TimeoutError("database_timeout") from None
        raise ValueError("invalid_database") from None
    for timestamp in (first_bucket, coverage[0], coverage[1]):
        if timestamp is not None:
            nonnegative(timestamp)
    retained_in, retained_out, source_count = map(nonnegative, coverage[2:])
    items = []
    for row in rows:
        ip, incoming, outgoing, total = row[:4]
        address = ipaddress.ip_address(ip)
        incoming, outgoing, total = map(nonnegative, (incoming, outgoing, total))
        if total != incoming + outgoing:
            raise ValueError("invalid_source_total")
        items.append({"rank": len(items) + 1, "ip": str(address), "ip_version": address.version,
            "in_bytes": incoming, "out_bytes": outgoing, "total_bytes": total})
    return {"query_started_at": query_started_at, "query_finished_at": int(time.time()),
        "database_first_bucket_at": first_bucket, "first_retained_bucket_at": coverage[0],
        "last_retained_bucket_at": coverage[1], "retained_in_bytes": retained_in,
        "retained_out_bytes": retained_out, "retained_total_bytes": retained_in + retained_out,
        "retained_source_count": source_count, "items": items}
state["monthly_usage"] = {"month": month, "timezone": time.strftime("%Z", local_now),
    "utc_offset": time.strftime("%z", local_now), "period_start": month_start,
    "period_end": now, "in_bytes": in_bytes, "out_bytes": out_bytes,
    "total_bytes": total_bytes, "updated_at": updated_at,
    "status": "ok", "measurement": "host_nftables_counters", "aws_billing_equivalent": False,
    "limitation": "Network_stats measured counters; collection gaps and excluded traffic may exist. Not the AWS billing meter."}
state["top_sources"] = {"identity_kind": "remote_ip", "verified_user_identity": False,
    "identity_note": "IPs are traffic peers, not verified people or account users.",
    "month": month, "period_start": month_start, "period_end": now,
    "timezone": time.strftime("%Z", local_now), "utc_offset": time.strftime("%z", local_now),
    "direction": "all", "sort_by": "in_bytes_plus_out_bytes", "limit": 10,
    "window_basis": "bucket_start",
    "coverage": "partial", "complete_month": False, "retention_days": retention_days,
    "coverage_limitation": "Top IPs within retained buckets of this month, not a guaranteed complete-month ranking. Older detail is pruned; collection gaps may exist.",
    "items": [], "status": "error", "error_kind": None}
try:
    state["top_sources"].update(read_rankings())
    state["top_sources"]["status"] = "ok" if state["top_sources"]["items"] else "empty"
except TimeoutError:
    state["top_sources"]["error_kind"] = "timeout"
except (ValueError, TypeError, KeyError):
    state["top_sources"]["error_kind"] = "parse"
if isinstance(state.get("collector"), dict):
    collector = state["collector"]
    state["collector"] = {k: collector[k] for k in ("enabled", "last_run_at", "last_rows", "poll_interval_seconds") if k in collector}
    state["collector"]["has_error"] = bool(collector.get("last_error"))
# Aggregate traffic/budget/collector health only: never credentials or raw logs.
print(json.dumps({k: state[k] for k in ("time", "connections", "totals", "budget", "collector", "nftables", "lan_exclusion", "monthly_usage", "top_sources") if k in state}))
'''


def remote_program(snapshot: str, public_host: str = "www.rui-blog.link") -> str:
    """Static wrapper suppresses exception details that might include secrets."""
    if snapshot == "sd2_players":
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", public_host):
            raise ValueError("invalid_public_host")
        # Bind the HTTPS login to the same administrator-selected SSH host.
        # Copying a profile to another host must not send its password here.
        operation = _SD2_PROGRAM.replace('origin = "https://www.rui-blog.link"',
                                         "origin = " + json.dumps("https://" + public_host))
    elif snapshot == "network_stats":
        operation = (
            "import subprocess\n"
            "p = subprocess.run(['sudo', '-n', 'docker', 'exec', '-i', 'network-stats', 'python', '-'], "
            f"input={_guarded(_NETWORK_PROGRAM)!r}.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25)\n"
            "if p.returncode: raise ConnectionError('collector_unavailable')\n"
            "print(p.stdout.decode())\n"
        )
    else:
        raise ValueError("unknown_snapshot")
    return _guarded(operation)


def _guarded(operation: str) -> str:
    return (
        "import json, urllib.error, socket, subprocess\ntry:\n"
        + "\n".join("    " + line for line in operation.splitlines())
        + "\nexcept urllib.error.HTTPError as e:\n"
        "    print(json.dumps({'error_kind': 'auth' if e.code in (401,403) else 'unreachable'}))\n"
        "except (TimeoutError, socket.timeout, subprocess.TimeoutExpired):\n"
        "    print(json.dumps({'error_kind': 'timeout'}))\n"
        "except urllib.error.URLError as e:\n"
        "    print(json.dumps({'error_kind': 'timeout' if isinstance(e.reason, (TimeoutError, socket.timeout)) else 'unreachable'}))\n"
        "except (ValueError, KeyError, TypeError):\n"
        "    print(json.dumps({'error_kind': 'parse'}))\n"
        "except Exception:\n"
        "    print(json.dumps({'error_kind': 'unreachable'}))\n"
    )


class SSHSnapshotCollector:
    def __init__(self, options: dict, *, timeout: float = 30):
        self.options = SSHSnapshotOptions.model_validate(options)
        self.timeout = timeout

    async def fetch(self) -> dict:
        value = self.options
        args = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2",
                "-i", value.key_file, "-p", str(value.port), value.ssh_target, "python3", "-"]
        process_options: dict[str, Any] = {"creationflags": 0x08000000} if os.name == "nt" else {}
        process = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            **process_options)
        try:
            async with asyncio.timeout(self.timeout):
                assert process.stdin is not None and process.stdout is not None
                process.stdin.write(remote_program(value.snapshot, value.ssh_target.split("@", 1)[1]).encode("utf-8"))
                await process.stdin.drain()
                process.stdin.close()
                data = b""
                while chunk := await process.stdout.read(8192):
                    data += chunk
                    if len(data) > 128000:
                        raise SnapshotError("parse")
                await process.wait()
                if process.returncode:
                    raise SnapshotError("unreachable")
                try:
                    payload = json.loads(data)
                except (ValueError, UnicodeError):
                    raise SnapshotError("parse") from None
                if not isinstance(payload, dict):
                    raise SnapshotError("parse")
                if payload.get("error_kind"):
                    raise SnapshotError(str(payload["error_kind"]))
                return payload
        except TimeoutError:
            raise SnapshotError("timeout") from None
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()


def build_ssh_collector(source):
    """MessageFeed plugin boundary; only static error categories cross it."""
    from .message_feed import FeedFetchError

    collector = SSHSnapshotCollector(source.options, timeout=source.timeout_seconds)

    class Adapter:
        async def fetch(self):
            try:
                return await collector.fetch()
            except SnapshotError as exc:
                raise FeedFetchError(exc.kind) from None
            except OSError:
                raise FeedFetchError("unreachable") from None

    return Adapter()
