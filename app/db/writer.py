"""Dedicated single-writer queue offloading SQLite write transactions off the asyncio event loop."""
from __future__ import annotations

import asyncio
import queue
import threading
from typing import Any, Callable, TypeVar

T = TypeVar("T")


class AsyncDBWriter:
    """
    Serializes all SQLite write operations onto one dedicated OS worker thread.
    Prevents SQLITE_BUSY write-lock contention and prevents blocking the asyncio event loop.
    """

    def __init__(self, max_queue_size: int = 2048):
        self._q: queue.Queue[tuple[Callable[[], Any], asyncio.AbstractEventLoop, asyncio.Future[Any]] | None] = (
            queue.Queue(maxsize=max_queue_size)
        )
        self._started = False
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            self._thread = threading.Thread(target=self._worker_loop, name="sqlite-single-writer", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        with self._lock:
            if not self._started:
                return
            self._started = False
            self._q.put(None)
            if self._thread:
                self._thread.join(timeout=timeout)
                self._thread = None

    def _worker_loop(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                self._q.task_done()
                break
            fn, loop, fut = item
            try:
                res = fn()
                if not loop.is_closed():
                    loop.call_soon_threadsafe(self._resolve_future, fut, res, None)
            except BaseException as exc:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(self._resolve_future, fut, None, exc)
            finally:
                self._q.task_done()

    @staticmethod
    def _resolve_future(fut: asyncio.Future[Any], result: Any, exc: BaseException | None) -> None:
        if fut.done():
            return
        if exc is not None:
            fut.set_exception(exc)
        else:
            fut.set_result(result)

    async def execute(self, fn: Callable[[], T]) -> T:
        """Schedule a synchronous write callable on the single-writer thread and await result."""
        if not self._started:
            self.start()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[T] = loop.create_future()
        await asyncio.to_thread(self._q.put, (fn, loop, fut))
        return await fut
