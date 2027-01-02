from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Iterator


@dataclass
class StreamJob:
    job_id: str
    scope_key: str
    kind: str
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    status: str = "running"  # 'running' | 'done' | 'error' | 'cancelled'
    text: str = ""
    thought: str = ""
    engine_state: dict[str, Any] | None = None
    status_text: str = ""
    notice: str = ""
    error: str = ""
    stop_event: threading.Event = field(default_factory=threading.Event)
    subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any] | None]]] = field(default_factory=list)

    def to_snapshot(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "scope_key": self.scope_key,
            "kind": self.kind,
            "status": self.status,
            "text": self.text,
            "thought": self.thought,
            "engine_state": self.engine_state,
            "status_text": self.status_text,
            "notice": self.notice,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class AIStreamHub:
    """純記憶體 AI 串流任務中樞（零 SSD 寫入）：手機關螢幕或切 App 斷線時 PC 仍持續生成，解鎖後可無縫接回進度或完整結果。"""

    def __init__(self, max_jobs: int = 16) -> None:
        self._max_jobs = max(4, int(max_jobs))
        self._lock = threading.RLock()
        self._jobs: OrderedDict[str, StreamJob] = OrderedDict()

    def _trim_locked(self) -> None:
        while len(self._jobs) > self._max_jobs:
            # 優先淘汰已結束的最舊任務，避免誤刪仍在跑的任務
            drop_key = None
            for k, job in self._jobs.items():
                if job.status != "running":
                    drop_key = k
                    break
            if drop_key is None:
                drop_key = next(iter(self._jobs))
            self._jobs.pop(drop_key, None)

    def _broadcast_locked(self, job: StreamJob, event: dict[str, Any] | None) -> None:
        dead: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any] | None]]] = []
        for loop, q in list(job.subscribers):
            try:
                loop.call_soon_threadsafe(q.put_nowait, event)
            except Exception:
                dead.append((loop, q))
        for item in dead:
            if item in job.subscribers:
                job.subscribers.remove(item)

    def start_job(
        self,
        *,
        kind: str,
        scope_key: str,
        producer_fn: Callable[[threading.Event], Iterator[dict[str, Any]]],
    ) -> StreamJob:
        job_id = uuid.uuid4().hex[:16]
        job = StreamJob(job_id=job_id, scope_key=scope_key or kind, kind=kind)
        with self._lock:
            self._jobs[job_id] = job
            self._trim_locked()

        def _worker() -> None:
            try:
                for ev in producer_fn(job.stop_event):
                    if job.stop_event.is_set():
                        break
                    etype = ev.get("type")
                    with self._lock:
                        job.updated_at = time.time()
                        if etype == "status":
                            job.status_text = str(ev.get("text") or "")
                        elif etype == "delta":
                            job.status_text = ""
                            job.text += str(ev.get("text") or "")
                        elif etype == "thought":
                            job.thought = str(ev.get("text") or "")
                        elif etype == "state":
                            if isinstance(ev.get("state"), dict):
                                job.engine_state = dict(ev["state"])
                        elif etype == "replace":
                            job.status_text = ""
                            job.text = str(ev.get("text") or "")
                            if ev.get("notice"):
                                job.notice = str(ev["notice"])
                        elif etype == "error":
                            job.status = "error"
                            job.error = str(ev.get("detail") or "AI 執行失敗")
                            job.status_text = ""
                        elif etype == "done":
                            if job.status == "running":
                                job.status = "done"
                            job.status_text = ""
                        self._broadcast_locked(job, ev)
            except (ValueError, RuntimeError) as exc:
                err_ev = {"type": "error", "detail": str(exc)}
                with self._lock:
                    job.status = "error"
                    job.error = str(exc)
                    job.status_text = ""
                    job.updated_at = time.time()
                    self._broadcast_locked(job, err_ev)
            except Exception as exc:
                detail = f"AI 執行失敗：{str(exc)[:200]}"
                err_ev = {"type": "error", "detail": detail}
                with self._lock:
                    job.status = "error"
                    job.error = detail
                    job.status_text = ""
                    job.updated_at = time.time()
                    self._broadcast_locked(job, err_ev)
            finally:
                with self._lock:
                    job.updated_at = time.time()
                    if job.stop_event.is_set() and job.status == "running":
                        job.status = "cancelled"
                        job.status_text = ""
                        self._broadcast_locked(job, {"type": "done", "cancelled": True})
                    elif job.status == "running":
                        job.status = "done"
                        job.status_text = ""
                        self._broadcast_locked(job, {"type": "done"})
                    self._broadcast_locked(job, None)
                    job.subscribers.clear()

        threading.Thread(target=_worker, daemon=True).start()
        return job

    def get_job(self, job_id: str) -> StreamJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self, *, scope_key: str | None = None, limit: int = 12) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._jobs.values())
        items.reverse()
        if scope_key:
            items = [j for j in items if j.scope_key == scope_key]
        return [j.to_snapshot() for j in items[: max(1, min(32, int(limit)))]]

    def cancel_job(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.status != "running":
                return False
            job.stop_event.set()
            return True

    def cancel_all_running(self) -> int:
        cnt = 0
        with self._lock:
            for job in self._jobs.values():
                if job.status == "running":
                    job.stop_event.set()
                    cnt += 1
        return cnt

    def clear_jobs(
        self,
        *,
        scope_key: str | None = None,
        kinds: set[str] | None = None,
    ) -> tuple[int, int]:
        # 清除指定範圍串流快取，避免使用者手動清空上下文後重整／重開復活舊輸出
        removed = 0
        cancelled = 0
        with self._lock:
            drop_ids = [
                jid
                for jid, job in self._jobs.items()
                if (not scope_key or job.scope_key == scope_key)
                and (not kinds or job.kind in kinds)
            ]
            for jid in drop_ids:
                job = self._jobs.pop(jid, None)
                if job is None:
                    continue
                removed += 1
                if job.status == "running":
                    job.stop_event.set()
                    cancelled += 1
        return removed, cancelled

    async def subscribe_sse(self, job: StreamJob, *, include_snapshot: bool = False) -> AsyncIterator[bytes]:
        """訂閱單一任務串流；用戶端斷線（如關螢幕）僅取消訂閱，絕不中止背景生成。"""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        initial_events: list[dict[str, Any]] = [{"type": "job", "job_id": job.job_id, "scope_key": job.scope_key, "kind": job.kind}]
        already_finished = False

        with self._lock:
            if include_snapshot:
                if job.thought:
                    initial_events.append({"type": "thought", "text": job.thought})
                if isinstance(job.engine_state, dict):
                    initial_events.append({"type": "state", "state": dict(job.engine_state), "changes": {}, "ended": False})
                if job.text:
                    initial_events.append({"type": "replace", "text": job.text, **({"notice": job.notice} if job.notice else {})})
                if job.status == "running" and job.status_text:
                    initial_events.append({"type": "status", "text": job.status_text})
            if job.status != "running":
                already_finished = True
                if job.status == "error":
                    initial_events.append({"type": "error", "detail": job.error or "AI 執行失敗"})
                else:
                    initial_events.append({"type": "done", "cancelled": job.status == "cancelled"})
            else:
                job.subscribers.append((loop, queue))

        try:
            for ev in initial_events:
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8")
            if already_finished:
                return
            while True:
                ev = await queue.get()
                if ev is None:
                    break
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8")
        finally:
            with self._lock:
                pair = (loop, queue)
                if pair in job.subscribers:
                    job.subscribers.remove(pair)
