"""Bounded concurrent review with pause/drain and durable per-paragraph checkpoints."""

from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import sqlite3
import threading
import time

from .llm_resolver import (
    SYSTEM_INSTRUCTIONS, ParagraphReviewResult, _load_records, _validate_result,
    aggregate_paragraphs, build_paragraph_prompt,
)
from .models import SegmentKind, ValidationStatus
from .roster import DISPLAY_NAME_BY_ID


def safe_error(exc, secret=""):
    message = str(exc)
    if secret:
        message = message.replace(secret, "[REDACTED]")
    return re.sub(r"ark-[A-Za-z0-9_-]{20,}", "[REDACTED]", message)[:1200]


class BatchReview:
    """Only the coordinator writes SQLite; UI communicates through events and a lock."""

    def __init__(self, input_path, output_dir, model, endpoint, client_factory):
        self.input_path = Path(input_path).resolve()
        self.output_dir = Path(output_dir).resolve()
        self.model, self.endpoint = model, endpoint
        self.client_factory = client_factory
        records = _load_records(self.input_path)
        hashes = {r.source_sha256 for r in records}
        if len(hashes) != 1:
            raise ValueError("语料必须来自同一个源文件。")
        self.paragraphs = aggregate_paragraphs(records)
        self.targets = {
            p.paragraph_id: i for i, p in enumerate(self.paragraphs)
            if any(s.kind is SegmentKind.DIALOGUE and s.speaker_id == "unknown"
                   and s.validation_status is ValidationStatus.NEEDS_REVIEW for s in p.segments)
        }
        identity = (hashlib.sha256(self.input_path.read_bytes()).hexdigest()
                    + model + endpoint + SYSTEM_INSTRUCTIONS + "paragraph-gui-v1-context10")
        self.run_id = hashlib.sha256(identity.encode()).hexdigest()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.output_dir / "reviews.sqlite3"
        with self._connection() as db:
            db.execute("CREATE TABLE IF NOT EXISTS results "
                       "(run_id TEXT, paragraph_id TEXT, payload TEXT, PRIMARY KEY(run_id, paragraph_id))")
            self.results = {}
            for pid, payload in db.execute("SELECT paragraph_id,payload FROM results WHERE run_id=?", (self.run_id,)):
                data = json.loads(payload)
                if pid not in self.targets:
                    continue
                if data["status"] == "completed":
                    _validate_result(ParagraphReviewResult.model_validate(data["result"]), self.paragraphs[self.targets[pid]])
                self.results[pid] = data
        self.events = queue.Queue()
        self.condition = threading.Condition()
        self.enabled = False
        self.stopping = False
        self.workers = 5
        self.limit = 0
        self.attempted = 0
        self.retry_generation = 0
        self.thread = None
        self.active = set()

    def _connection(self):
        db = sqlite3.connect(self.db_path, timeout=10)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def prompt(self, pid):
        return build_paragraph_prompt(self.paragraphs, self.targets[pid], 10)

    def snapshot(self):
        with self.condition:
            done = sum(r["status"] == "completed" for r in self.results.values())
            failed = sum(r["status"] == "failed" for r in self.results.values())
            unknown = sum(r.get("speaker_id") == "unknown" for r in self.results.values())
            return dict(total=len(self.targets), completed=done, failed=failed, unknown=unknown,
                        active=len(self.active), enabled=self.enabled, stopping=self.stopping)

    def resume(self, workers=5, limit=0, retry_failed=False):
        if not 1 <= workers <= 32 or limit < 0:
            raise ValueError("并发数应为 1–32，本轮段数应不小于 0。")
        with self.condition:
            if self.stopping:
                raise RuntimeError("任务正在关闭。")
            self.workers, self.limit = workers, limit
            if retry_failed:
                self.retry_generation += 1
            self.attempted = 0
            self.enabled = True
            if self.thread is None:
                self.thread = threading.Thread(target=self._coordinate, name="review-coordinator", daemon=True)
                self.thread.start()
            self.condition.notify_all()

    def pause(self):
        with self.condition:
            self.enabled = False
            self.condition.notify_all()
        self.events.put(("state", self.snapshot()))

    def close(self):
        with self.condition:
            self.enabled = False
            self.stopping = True
            self.condition.notify_all()

    def _request(self, pid):
        client = self.client_factory()
        started = time.monotonic()
        prompt = self.prompt(pid)
        # Each dispatched job finishes its bounded retry policy even if UI is paused.
        result, raw = client.resolve_details(prompt)
        assignment = _validate_result(result, self.paragraphs[self.targets[pid]])
        p = self.paragraphs[self.targets[pid]]
        return dict(status="completed", paragraph_id=pid, source_line=p.source_line,
                    text=p.text, speaker_id=assignment.speaker_id,
                    speaker_name=DISPLAY_NAME_BY_ID[assignment.speaker_id],
                    result=result.model_dump(mode="json"), raw_response=raw,
                    request=json.loads(prompt), model=self.model,
                    elapsed_seconds=round(time.monotonic()-started, 3),
                    generated_at=datetime.now(timezone.utc).isoformat(),
                    segment_overrides=[dict(segment_id=s.segment_id, text=s.text,
                        speaker_id=assignment.speaker_id, confidence=assignment.confidence,
                        method=f"llm_paragraph_review:{self.model}", reason=assignment.reason,
                        dialogue_mode=assignment.dialogue_mode.value)
                        for s in p.segments if s.kind is SegmentKind.DIALOGUE
                        and s.speaker_id == "unknown" and s.validation_status is ValidationStatus.NEEDS_REVIEW])

    def _lock_file(self):
        """OS releases the lock on crash, so a reopened GUI can safely resume."""
        handle = (self.output_dir / "analysis.lock").open("a+b")
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise RuntimeError("另一个窗口正在使用此结果目录。请关闭它后重试。") from None
        return handle

    def _coordinate(self):
        lock_handle = None
        try:
            lock_handle = self._lock_file()
            # Reload after obtaining exclusive ownership; another process may have completed work.
            with self._connection() as db:
                for pid, payload in db.execute("SELECT paragraph_id,payload FROM results WHERE run_id=?", (self.run_id,)):
                    if pid in self.targets:
                        with self.condition:
                            self.results[pid] = json.loads(payload)
            with ThreadPoolExecutor(max_workers=32) as pool, self._connection() as db:
                inflight = {}
                seen_retry = 0
                pending = [pid for pid in self.targets if pid not in self.results]
                while True:
                    with self.condition:
                        if self.retry_generation != seen_retry:
                            seen_retry = self.retry_generation
                            pending.extend(pid for pid in self.targets if
                                           self.results.get(pid, {}).get("status") == "failed"
                                           and pid not in pending and pid not in self.active)
                        while (self.enabled and not self.stopping and pending
                               and len(inflight) < self.workers
                               and (self.limit == 0 or self.attempted < self.limit)):
                            pid = pending.pop(0)
                            self.active.add(pid)
                            self.attempted += 1
                            self.events.put(("started", pid))
                            inflight[pool.submit(self._request, pid)] = pid
                        if not inflight:
                            if self.stopping:
                                break
                            if self.enabled and (not pending or self.limit and self.attempted >= self.limit):
                                self.enabled = False
                                self.events.put(("idle", "本轮结束；失败项可点击重试。" if not pending else "已达到本轮段数限制。"))
                            self.events.put(("state", self.snapshot()))
                            self.condition.wait(timeout=0.5)
                            continue
                    finished, _ = wait(inflight, timeout=0.15, return_when=FIRST_COMPLETED)
                    for future in finished:
                        pid = inflight.pop(future)
                        try:
                            payload = future.result()
                        except Exception as exc:
                            p = self.paragraphs[self.targets[pid]]
                            payload = dict(status="failed", paragraph_id=pid, source_line=p.source_line,
                                           text=p.text, error=safe_error(exc), model=self.model)
                            if any(code in payload["error"] for code in ("HTTP 401", "HTTP 403")):
                                self.pause()
                        # Report completion only after a successful durable checkpoint.
                        db.execute("INSERT OR REPLACE INTO results VALUES (?,?,?)",
                                   (self.run_id, pid, json.dumps(payload, ensure_ascii=False)))
                        db.commit()
                        with self.condition:
                            self.results[pid] = payload
                            self.active.discard(pid)
                        self.events.put(("result", payload))
                    self.events.put(("state", self.snapshot()))
        except Exception as exc:
            self.events.put(("fatal", safe_error(exc)))
        finally:
            if lock_handle:
                lock_handle.close()
            with self.condition:
                self.enabled = False
                self.stopping = True
            self.events.put(("closed", None))
