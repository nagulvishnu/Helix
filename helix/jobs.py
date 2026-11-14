"""Job dispatch: API → dispatcher → worker → orchestrator.

The problem this solves
-----------------------
An autonomous run can occupy a worker for fifteen minutes. If the API process is
also the thing holding that work, then deploys, autoscaling and rolling restarts
all have to interrupt it. Iteration 1 tied the run's lifetime to the request that
created it.

What is introduced here is the *seam*, not a queue. A distributed broker is
explicitly out of scope — a run queue is justified only when runs must survive
the loss of the process that accepted them, and Helix's existing reconciliation
already covers crash recovery for the single-process deployment. What matters is
that the boundary exists, is the *only* path work takes, and is tested:

* :class:`JobDispatcher` — what the API calls. It returns immediately.
* :class:`JobWorker` — what actually drives a run. ``handle_async`` is awaited by
  the in-process dispatcher on the API's loop; ``handle`` is the entry a separate
  worker process uses with nothing but a run id.
* :class:`InlineDispatcher` — the single-process deployment expressed through the
  interface.

Swapping in a real queue later means implementing ``JobDispatcher.submit`` (put
the run id on the queue) and running ``python -m helix.worker <run_id>`` — or a
loop that calls :meth:`Orchestrator.execute` — on the consumer side. Nothing in
the API, orchestrator or store changes, because the unit of work is already a run
id and the run's full state is persisted.

Known limits of the in-process dispatcher, stated rather than hidden: governance
counters, cancellation tokens and the event bus are process-local, so a
multi-process deployment additionally needs a shared backend for those (see the
deployment guide).
"""
from __future__ import annotations

import asyncio
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

from .bus import bus
from .observability import info


@dataclass
class Job:
    """A unit of background work. Deliberately small and serialisable."""

    id: str
    kind: str
    run_id: str
    project_id: str | None = None
    user_id: str | None = None
    enqueued_at: float = field(default_factory=time.time)
    attempts: int = 0
    priority: int = 0

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "run_id": self.run_id,
                "project_id": self.project_id, "user_id": self.user_id,
                "enqueued_at": self.enqueued_at, "attempts": self.attempts,
                "priority": self.priority}


class JobDispatcher(Protocol):
    """Accepts work and returns immediately.

    ``task_for`` and ``drain`` are part of the contract, not conveniences of the
    inline dispatcher: the orchestrator needs the task handle to guarantee a
    terminal state even for a job cancelled before its first step, and graceful
    shutdown needs to drain before releasing the database.
    """

    name: str

    def submit(self, job: Job) -> str: ...
    def cancel(self, job_id: str) -> bool: ...
    def pending(self) -> list[Job]: ...
    def task_for(self, job_id: str) -> "asyncio.Task[Any] | None": ...
    async def drain(self, timeout: float = 20.0) -> int: ...


class JobWorker(Protocol):
    """Executes one job to completion (or to cancellation)."""

    name: str

    def handle(self, job: Job) -> Any: ...


class WorkerNotFound(LookupError):
    pass


class WorkerRegistry:
    def __init__(self) -> None:
        self._workers: dict[str, JobWorker] = {}
        self._lock = threading.RLock()

    def register(self, kind: str, worker: JobWorker) -> None:
        with self._lock:
            self._workers[kind] = worker

    def get(self, kind: str) -> JobWorker:
        with self._lock:
            worker = self._workers.get(kind)
        if worker is None:
            raise WorkerNotFound(f"no worker registered for job kind {kind!r}")
        return worker

    def kinds(self) -> list[str]:
        with self._lock:
            return sorted(self._workers)


workers = WorkerRegistry()


def new_job(kind: str, run_id: str, project_id: str | None = None,
            user_id: str | None = None) -> Job:
    return Job(id=f"job_{uuid.uuid4().hex[:12]}", kind=kind, run_id=run_id,
               project_id=project_id, user_id=user_id)


class InlineDispatcher:
    """Run the job on the API's own event loop, but behind the interface.

    The dispatcher owns the asyncio task that drives the run, workers are looked
    up by job kind, and failures are reported as job events instead of being lost
    inside a task nobody awaits. It is honest about its limitation: the work
    still dies with this process (startup reconciliation then finalises it).
    """

    name = "inline"
    detached = True

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task] = {}
        self._jobs: dict[str, Job] = {}
        self._lock = threading.RLock()

    def submit(self, job: Job) -> str:
        with self._lock:
            self._jobs[job.id] = job
        loop = _running_loop()
        if loop is None:
            # No event loop (sync embedding / tests): run the worker inline so
            # behaviour is never silently skipped.
            self._execute(job)
            return job.id
        task = loop.create_task(self._execute_async(job), name=job.id)
        with self._lock:
            self._tasks[job.id] = task
        task.add_done_callback(lambda _t, jid=job.id: self._forget(jid))
        bus.publish("job.submitted", job.run_id, job=job.public(), dispatcher=self.name)
        return job.id

    def _forget(self, job_id: str) -> None:
        with self._lock:
            self._tasks.pop(job_id, None)
            self._jobs.pop(job_id, None)

    def task_for(self, job_id: str) -> asyncio.Task | None:
        with self._lock:
            return self._tasks.get(job_id)

    async def _execute_async(self, job: Job) -> None:
        started = time.time()
        bus.publish("job.started", job.run_id, job=job.public())
        try:
            worker = workers.get(job.kind)
            handle_async = getattr(worker, "handle_async", None)
            if handle_async is not None:
                await handle_async(job)
            else:
                await asyncio.to_thread(worker.handle, job)
        except asyncio.CancelledError:
            bus.publish("job.cancelled", job.run_id, job=job.public())
            raise
        except Exception as exc:
            bus.publish("job.failed", job.run_id, job=job.public(),
                        error=f"{type(exc).__name__}: {exc}")
            info("job.failed", job_id=job.id, kind=job.kind, run_id=job.run_id,
                 error=f"{type(exc).__name__}")
            return
        bus.publish("job.finished", job.run_id, job=job.public(),
                    duration_s=round(time.time() - started, 3))

    def _execute(self, job: Job) -> Any:
        started = time.time()
        bus.publish("job.started", job.run_id, job=job.public())
        try:
            worker = workers.get(job.kind)
            result = worker.handle(job)
        except Exception as exc:
            bus.publish("job.failed", job.run_id, job=job.public(),
                        error=f"{type(exc).__name__}: {exc}")
            info("job.failed", job_id=job.id, kind=job.kind, run_id=job.run_id,
                 error=f"{type(exc).__name__}")
            raise
        bus.publish("job.finished", job.run_id, job=job.public(),
                    duration_s=round(time.time() - started, 3))
        return result

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            task = self._tasks.get(job_id)
        if task is None or task.done():
            return False
        return task.cancel()

    def pending(self) -> list[Job]:
        with self._lock:
            return [j for j in self._jobs.values()]

    def active_job_for_run(self, run_id: str) -> str | None:
        with self._lock:
            for job_id, task in self._tasks.items():
                job = self._jobs.get(job_id)
                if not task.done() and job is not None and job.run_id == run_id:
                    return job_id
        return None

    async def drain(self, timeout: float = 20.0) -> int:
        """Wait for in-flight jobs, cancelling whatever is left. Returns the
        number of jobs that did not finish in time."""
        with self._lock:
            tasks = [t for t in self._tasks.values() if not t.done()]
        if not tasks:
            return 0
        _done, pending = await asyncio.wait(tasks, timeout=timeout)
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        return len(pending)


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


class RunWorker:
    """The worker that drives an autonomous run.

    ``handle_async`` is what the in-process dispatcher awaits on the API's loop;
    ``handle`` is what a separate worker process calls with nothing but a run id.
    Both end in the same orchestrator code path.
    """

    name = "run"

    def __init__(self) -> None:
        # In one process the orchestrator that admitted a run is the one that
        # holds its live context (token, workspace, in-memory state), so the
        # in-process dispatcher routes the job back to it. A separate worker
        # process has no binding and uses its own orchestrator, rebuilding the
        # context from the store.
        self._bound: dict[str, Any] = {}
        self._lock = threading.Lock()

    def bind(self, run_id: str, orch: Any) -> None:
        with self._lock:
            self._bound[run_id] = orch

    def _orchestrator_for(self, run_id: str) -> Any:
        with self._lock:
            orch = self._bound.get(run_id)
        if orch is not None:
            return orch
        from .orchestrator.engine import orchestrator

        return orchestrator

    async def handle_async(self, job: Job) -> Any:
        info("job.run.start", run_id=job.run_id, project_id=job.project_id,
             user_id=job.user_id, job_id=job.id)
        try:
            return await self._orchestrator_for(job.run_id).run_coroutine(job.run_id)
        finally:
            with self._lock:
                self._bound.pop(job.run_id, None)

    def handle(self, job: Job) -> Any:
        info("job.run.start", run_id=job.run_id, project_id=job.project_id,
             user_id=job.user_id, job_id=job.id)
        return self._orchestrator_for(job.run_id).execute(job.run_id)


run_worker = RunWorker()
workers.register("run", run_worker)

dispatcher: JobDispatcher = InlineDispatcher()


def set_dispatcher(d: JobDispatcher) -> JobDispatcher:
    global dispatcher
    dispatcher = d
    return dispatcher
