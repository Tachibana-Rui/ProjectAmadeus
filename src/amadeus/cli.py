"""Single entry point for local services, corpus maintenance and diagnostics."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import sys
from pathlib import Path
from typing import Any

from .config import Settings, load_settings
from .contracts import LOCAL_PRINCIPAL, Principal


def emit(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def local_file(path: Path, *, max_bytes: int = 20_000_000) -> str:
    if not path.is_file() or path.stat().st_size > max_bytes:
        raise ValueError("Input file missing or too large")
    if path.suffix.lower() == ".pdf":
        from pypdf import PdfReader

        document = PdfReader(path)
        if document.is_encrypted:
            raise ValueError("Encrypted PDFs are not supported")
        if len(document.pages) > 1000:
            raise ValueError("Split this PDF into smaller documents")
        return "\n\n".join(
            f"[page {n}]\n{page.extract_text() or ''}" for n, page in enumerate(document.pages, 1)
        )
    if path.suffix.lower() not in {".txt", ".md", ".markdown", ".csv"}:
        raise ValueError("Supported input formats: txt, md, csv, pdf")
    return path.read_text(encoding="utf-8-sig")


async def knowledge_command(settings: Settings, args: argparse.Namespace) -> None:
    from .knowledge import KnowledgeService

    service = KnowledgeService(settings)
    await service.start()
    try:
        if args.command == "search":
            result = await service.search(
                args.query,
                principal=LOCAL_PRINCIPAL,
                purpose=args.purpose,
                spoilers=not args.no_spoilers,
                timeline=args.timeline,
            )
            emit(result.model_dump())
        elif args.command == "ingest":
            path = Path(args.file).resolve()
            text = local_file(path)
            metadata = {
                "title": args.title or path.name,
                "authors": args.author,
                "year": args.year,
                "source_kind": "paper" if args.doi or args.url else "note",
            }
            if args.doi:
                metadata["doi"] = args.doi
            if args.url:
                metadata["url"] = args.url
            emit(await service.ingest(LOCAL_PRINCIPAL, text, metadata))
        elif args.command == "publish":
            emit(await service.publish(LOCAL_PRINCIPAL, args.manifest))
        elif args.command == "rollback":
            emit(await service.rollback(LOCAL_PRINCIPAL))
        else:
            emit(
                {
                    "knowledge": await service.ready(),
                    "provider_configured": bool(settings.key()),
                    "model": settings.model,
                    "python": sys.version.split()[0],
                    "root": str(settings.root),
                }
            )
    finally:
        await service.close()


def create_client(settings: Settings, args: argparse.Namespace) -> None:
    """Persist generated credentials locally, without echoing them to terminals."""
    principal = Principal(
        tenant_id=args.tenant,
        user_id=args.user,
        agent_id=args.agent,
        system_id=args.system,
        scopes=frozenset(args.scope),
        task_ids=frozenset(args.task) if args.task else frozenset(),
    )
    target = settings.path(settings.auth_file)
    credentials = target.with_name(f"client-{hashlib.sha256(args.agent.encode()).hexdigest()[:12]}.token")
    if credentials.exists():
        raise ValueError("A credential file already exists for this agent; nothing was changed")
    value = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {"clients": []}
    if any(item["principal"]["agent_id"] == args.agent for item in value["clients"]):
        raise ValueError("Client identity already exists")
    token = secrets.token_urlsafe(48)
    target.parent.mkdir(parents=True, exist_ok=True)
    with credentials.open("x", encoding="utf-8") as stream:
        stream.write(token + "\n")
    if os.name != "nt":
        credentials.chmod(0o600)
    value["clients"].append(
        {
            "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
            "principal": principal.model_dump(mode="json"),
        }
    )
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(target)
    emit(
        {
            "credential_file": str(credentials),
            "identity": principal.model_dump(mode="json"),
            "restart_required": True,
            "notice": "Token is stored locally, not printed. Restrict the api directory ACL.",
        }
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="amadeus", description="Amadeus local research assistant")
    parser.add_argument("--config", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="Start Web, REST and MCP HTTP on loopback")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    commands.add_parser("mcp", help="Run MCP stdio server")
    commands.add_parser("doctor", help="Check configuration and local index without calling LLM")
    search = commands.add_parser("search")
    search.add_argument("query")
    search.add_argument("--purpose", choices=["lore", "style", "research"], default="lore")
    search.add_argument("--timeline", default="all")
    search.add_argument("--no-spoilers", action="store_true")
    ingest = commands.add_parser("ingest")
    ingest.add_argument("file")
    ingest.add_argument("--title")
    ingest.add_argument("--author", action="append", default=[])
    ingest.add_argument("--year", type=int)
    ingest.add_argument("--doi")
    ingest.add_argument("--url")
    publish = commands.add_parser("publish")
    publish.add_argument("manifest")
    commands.add_parser("rollback")
    client = commands.add_parser("client-add", help="Create task-scoped MCP/REST client; never prints token")
    client.add_argument("--agent", required=True)
    client.add_argument("--system", default="external")
    client.add_argument("--tenant", default="local")
    client.add_argument("--user", default="owner")
    client.add_argument("--scope", action="append", required=True)
    client.add_argument("--task", action="append", default=[])
    args = parser.parse_args()
    settings = load_settings(args.config)
    try:
        if args.command == "serve":
            import uvicorn
            from .api import create_app
            from .security import load_clients, loopback

            updates = {
                name: getattr(args, name) for name in ("host", "port") if getattr(args, name) is not None
            }
            validated_settings = Settings.model_validate({**settings.model_dump(), **updates})
            # Private credentials are deliberately excluded from model_dump().
            # Preserve the saved connection when validating CLI host/port overrides.
            validated_settings._llm_key_override = settings._llm_key_override
            validated_settings._llm_key_source = settings._llm_key_source
            settings = validated_settings
            if not loopback(settings.host) and not load_clients(settings.path(settings.auth_file)):
                parser.error("Non-loopback serving requires configured clients and a TLS reverse proxy")
            app = create_app(settings)
            server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    host=settings.host,
                    port=settings.port,
                    workers=1,
                    proxy_headers=bool(settings.mobile_endpoints),
                    forwarded_allow_ips="127.0.0.1,::1",
                    access_log=False,
                    log_level="warning",
                    ws="none",
                )
            )
            app.state.request_shutdown = lambda: setattr(server, "should_exit", True)
            server.run()
            if not server.started:
                raise SystemExit(1)
        elif args.command == "mcp":
            from .mcp_server import run_stdio

            run_stdio(settings)
        elif args.command == "client-add":
            create_client(settings, args)
        else:
            asyncio.run(knowledge_command(settings, args))
    except (ValueError, PermissionError, FileNotFoundError) as error:
        # Only application-authored errors; never emit remote HTTP bodies/credentials.
        print(
            f"Command failed: {type(error).__name__}. Check input and local configuration.", file=sys.stderr
        )
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
