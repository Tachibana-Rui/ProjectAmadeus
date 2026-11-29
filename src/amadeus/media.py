"""Owned, bounded chat attachments. Files are data, never executable instructions.

Images are decoded and re-encoded before storage or transmission. Documents are
extracted locally; their original bytes are not retained. Nothing here fetches a
URL, imports an uploaded file, or persists image base64 in chat history.
"""

from __future__ import annotations

import base64
import hashlib
import io
import re
import secrets
import time
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

from amadeus.config import Settings
from amadeus.contracts import Principal
from amadeus.core.safety import contains_secret
from amadeus.core.store import Store

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
MAX_ATTACHMENTS = 8
MAX_IMAGES = 4
MAX_DOCUMENTS = 4
MAX_DOCUMENT_CHARS = 12000
MAX_PDF_PAGES = 30
IMAGE_TOKEN_ALLOWANCE = 4096
_ID = re.compile(r"media_[A-Za-z0-9_-]{32}\Z")
_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
_DOCUMENT_TYPES = {".txt": "text/plain", ".md": "text/markdown", ".pdf": "application/pdf"}


@dataclass(frozen=True)
class MediaAttachment:
    attachment_id: str
    filename: str
    kind: str
    mime: str
    size: int
    sha256: str
    text: str = ""
    image_data_url: str = field(default="", repr=False)
    metadata: dict[str, Any] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        return {
            "attachment_id": self.attachment_id,
            "filename": self.filename,
            "kind": self.kind,
            "mime": self.mime,
            "size": self.size,
            "sha256": self.sha256,
            **self.metadata,
        }


class MediaService:
    def __init__(self, settings: Settings, store: Store) -> None:
        self.settings = settings
        self.store = store
        self.root = (settings.path(settings.runtime_dir) / "media").resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _session(self, principal: Principal, session_id: str, scope: str) -> dict[str, Any]:
        row = self.store.get("session", session_id, principal)
        principal.require(scope, row["task"])
        if row["agent"] != principal.agent_id and not ({"*", "admin"} & principal.scopes):
            raise PermissionError("Session belongs to another agent")
        return row

    def _path(self, attachment_id: str) -> Path:
        if not _ID.fullmatch(attachment_id):
            raise ValueError("Invalid attachment identifier")
        path = (self.root / (attachment_id + ".bin")).resolve()
        if path.parent != self.root:
            raise ValueError("Invalid attachment path")
        return path

    def _get(self, principal: Principal, session_id: str, attachment_id: str, scope: str) -> dict[str, Any]:
        self._session(principal, session_id, scope)
        self._path(attachment_id)
        row = self.store.get("media", attachment_id, principal)
        if row["session"] != session_id:
            raise LookupError("Attachment does not belong to this session")
        if row["agent"] != principal.agent_id and not ({"*", "admin"} & principal.scopes):
            raise PermissionError("Attachment belongs to another agent")
        return row["payload"]

    @staticmethod
    def _image(raw: bytes, expected: str) -> tuple[bytes, dict[str, Any]]:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(raw)) as original:
                    if Image.MIME.get(original.format or "") != expected:
                        raise ValueError("Image bytes do not match the declared type")
                    if getattr(original, "n_frames", 1) != 1:
                        raise ValueError("Animated images are not supported")
                    if max(original.size) > 10000 or original.width * original.height > MAX_IMAGE_PIXELS:
                        raise ValueError("Image exceeds the 16 megapixel limit")
                    original.load()
                    oriented = ImageOps.exif_transpose(original)
                    oriented.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
                    canvas = Image.new("RGB", oriented.size, "white")
                    if "A" in oriented.getbands() or "transparency" in oriented.info:
                        rgba = oriented.convert("RGBA")
                        canvas.paste(rgba, mask=rgba.getchannel("A"))
                    else:
                        canvas.paste(oriented.convert("RGB"))
                    output = io.BytesIO()
                    canvas.save(output, format="JPEG", quality=90, optimize=True)
                    return output.getvalue(), {
                        "width": canvas.width,
                        "height": canvas.height,
                        "original_width": original.width,
                        "original_height": original.height,
                        "normalized": True,
                        "metadata_stripped": True,
                    }
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise ValueError("Invalid or unsafe image") from None

    @staticmethod
    def _document(raw: bytes, extension: str) -> tuple[str, dict[str, Any]]:
        metadata: dict[str, Any] = {"extraction": "local_text", "truncated": False}
        if extension == ".pdf":
            if not raw.startswith(b"%PDF-"):
                raise ValueError("File does not contain a PDF")
            try:
                from pypdf import PdfReader

                reader = PdfReader(io.BytesIO(raw), strict=False)
                if reader.is_encrypted:
                    raise ValueError("Encrypted PDFs are not supported")
                page_count = len(reader.pages)
                parts: list[str] = []
                characters = 0
                extracted_pages = 0
                content_bytes = 0
                for page in reader.pages[:MAX_PDF_PAGES]:
                    contents = page.get_contents()
                    if contents:
                        content_bytes += len(contents.get_data())
                        if content_bytes > 8 * 1024 * 1024:
                            raise ValueError("PDF decoded page contents exceed the extraction limit")
                    # Links, JavaScript, embedded files, and forms are not executed or fetched.
                    text = (page.extract_text() or "")[: MAX_DOCUMENT_CHARS + 1]
                    extracted_pages += 1
                    parts.append(f"[第 {extracted_pages} 页]\n{text}")
                    characters += len(parts[-1])
                    if characters > MAX_DOCUMENT_CHARS:
                        break
                text = "\n\n".join(parts)
                if not any(part.split("\n", 1)[-1].strip() for part in parts):
                    raise ValueError("PDF has no extractable text; upload page images instead")
                metadata.update({"pages": page_count, "pages_extracted": extracted_pages})
                metadata["truncated"] = extracted_pages < page_count or len(text) > MAX_DOCUMENT_CHARS
            except ValueError:
                raise
            except Exception:
                raise ValueError("PDF could not be safely extracted") from None
        else:
            if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                encoding = "utf-16"
            else:
                encoding = "utf-8-sig"
            try:
                text = raw.decode(encoding)
            except UnicodeError:
                raise ValueError("Text documents must be UTF-8 or BOM-marked UTF-16") from None
            if any(ord(character) < 32 and character not in "\t\r\n" for character in text):
                raise ValueError("Text document contains binary control characters")
            metadata["truncated"] = len(text) > MAX_DOCUMENT_CHARS
        if not text.strip():
            raise ValueError("Document is empty")
        metadata["extracted_characters"] = min(len(text), MAX_DOCUMENT_CHARS)
        return text[:MAX_DOCUMENT_CHARS], metadata

    def upload(
        self, principal: Principal, session_id: str, filename: str, mime: str, raw: bytes
    ) -> dict[str, Any]:
        session = self._session(principal, session_id, "chat:write")
        if (
            not filename
            or len(filename) > 160
            or any(character in filename for character in '/\\:<>|?*"')
            or any(ord(character) < 32 for character in filename)
            or filename in {".", ".."}
        ):
            raise ValueError("Invalid attachment filename")
        if not raw or len(raw) > MAX_UPLOAD_BYTES:
            raise ValueError("Attachment must contain 1–20 MiB")
        extension = Path(filename).suffix.lower()
        expected = {**_IMAGE_TYPES, **_DOCUMENT_TYPES}.get(extension)
        if expected is None:
            raise ValueError("Supported attachments: PNG, JPEG, WebP, TXT, Markdown, PDF")
        declared = mime.split(";", 1)[0].strip().lower()
        allowed = {expected}
        if extension in {".txt", ".md"}:
            allowed |= {"", "application/octet-stream", "text/plain", "text/markdown"}
        if declared not in allowed:
            raise ValueError("Attachment MIME type and extension disagree")
        if contains_secret(filename, self.settings.key()):
            raise ValueError("Attachment filename contains sensitive data")
        if extension in _IMAGE_TYPES:
            if len(raw) > MAX_IMAGE_BYTES:
                raise ValueError("Images must not exceed 10 MiB")
            stored, metadata = self._image(raw, expected)
            kind, stored_mime = "image", "image/jpeg"
        else:
            text, metadata = self._document(raw, extension)
            if contains_secret(text, self.settings.key()):
                raise ValueError("Remove secrets from the document before sending it to a model")
            stored, kind, stored_mime = text.encode("utf-8"), "document", "text/plain"
        attachment_id = "media_" + secrets.token_urlsafe(24)
        payload = {
            "attachment_id": attachment_id,
            "filename": filename,
            "kind": kind,
            "mime": stored_mime,
            "original_mime": expected,
            "size": len(raw),
            "stored_size": len(stored),
            "sha256": hashlib.sha256(stored).hexdigest(),
            **metadata,
        }
        # Quotas are checked under the same lock as insertion, including concurrent uploads.
        with self.store.lock:
            rows = self.store.db.execute(
                "SELECT session,payload FROM entities WHERE kind='media'"
            ).fetchall()
            import json

            local = [json.loads(row["payload"]) for row in rows if row["session"] == session_id]
            total = sum(json.loads(row["payload"])["stored_size"] for row in rows)
            if len(local) >= 40 or sum(item["size"] for item in local) + len(raw) > 200 * 1024 * 1024:
                raise ValueError("Session attachment storage limit reached; remove unused attachments")
            if total + len(stored) > 1024 * 1024 * 1024:
                raise ValueError("Attachment storage limit reached")
            path = self._path(attachment_id)
            try:
                with path.open("xb") as target:
                    target.write(stored)
                self.store.put("media", attachment_id, principal, payload, task=session["task"], session=session_id)
            except Exception:
                path.unlink(missing_ok=True)
                raise
        return payload

    def prepare(self, principal: Principal, session_id: str, ids: list[str]) -> list[MediaAttachment]:
        self._session(principal, session_id, "chat:write")
        if len(ids) > MAX_ATTACHMENTS or len(set(ids)) != len(ids):
            raise ValueError("At most eight distinct attachments are allowed")
        records = [self._get(principal, session_id, item, "chat:write") for item in ids]
        if sum(item["size"] for item in records) > MAX_UPLOAD_BYTES:
            raise ValueError("Combined attachments must not exceed 20 MiB")
        if sum(item["kind"] == "image" for item in records) > MAX_IMAGES:
            raise ValueError("At most four images are allowed")
        if sum(item["kind"] == "document" for item in records) > MAX_DOCUMENTS:
            raise ValueError("At most four documents are allowed")
        result = []
        for item in records:
            raw, mime = self.read(principal, session_id, item["attachment_id"], scope="chat:write")
            metadata = {k: v for k, v in item.items() if k not in {
                "attachment_id", "filename", "kind", "mime", "size", "sha256"
            }}
            result.append(MediaAttachment(
                attachment_id=item["attachment_id"], filename=item["filename"], kind=item["kind"],
                mime=mime, size=item["size"], sha256=item["sha256"], metadata=metadata,
                image_data_url="data:" + mime + ";base64," + base64.b64encode(raw).decode("ascii")
                if item["kind"] == "image" else "",
                text=raw.decode("utf-8") if item["kind"] == "document" else "",
            ))
        return result

    def read(
        self, principal: Principal, session_id: str, attachment_id: str, *, scope: str = "chat:read"
    ) -> tuple[bytes, str]:
        item = self._get(principal, session_id, attachment_id, scope)
        try:
            with self._path(attachment_id).open("rb") as source:
                raw = source.read(MAX_UPLOAD_BYTES + 1)
        except OSError:
            raise LookupError("Attachment is no longer available") from None
        if len(raw) != item["stored_size"] or hashlib.sha256(raw).hexdigest() != item["sha256"]:
            raise ValueError("Attachment integrity verification failed")
        return raw, item["mime"]

    def delete(self, principal: Principal, session_id: str, attachment_id: str) -> dict[str, Any]:
        self._get(principal, session_id, attachment_id, "chat:write")
        self._path(attachment_id).unlink(missing_ok=True)
        self.store.delete("media", attachment_id, principal)
        return {"attachment_id": attachment_id, "deleted": True}

    def delete_session(self, principal: Principal, session_id: str) -> None:
        # Store.list is a UI-oriented listing capped at 1000 rows, not a complete
        # cleanup inventory. Authorize first and query the exact owned session.
        with self.store.lock:
            self._session(principal, session_id, "chat:write")
            rows = self.store.db.execute(
                "SELECT id FROM entities WHERE kind='media' AND session=? AND tenant=? AND user=?",
                (session_id, principal.tenant_id, principal.user_id),
            ).fetchall()
            for row in rows:
                self._path(row["id"]).unlink(missing_ok=True)
                self.store.delete("media", row["id"], principal)

    def purge(self) -> int:
        """Remove orphaned normalized files, including rows expired by Runtime retention."""
        with self.store.lock:
            active = {row[0] for row in self.store.db.execute("SELECT id FROM entities WHERE kind='media'")}
        removed = 0
        for candidate in self.root.glob("media_*.bin"):
            if _ID.fullmatch(candidate.stem) and candidate.stem not in active:
                path = self._path(candidate.stem)
                # Avoid racing an upload whose file exists but whose row is not committed yet.
                try:
                    if time.time() - path.stat().st_mtime > 300:
                        path.unlink(missing_ok=True)
                        removed += 1
                except FileNotFoundError:
                    # An explicit delete can race this best-effort startup cleanup.
                    continue
        return removed
