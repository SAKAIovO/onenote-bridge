"""Serialize requests in a dedicated COM apartment."""
from collections.abc import Callable
from concurrent.futures import Future
from queue import Empty, Queue
from threading import Lock, Thread
from typing import TypeVar

import pythoncom

from .client import OneNote
from .mutex import com_mutex

T = TypeVar("T")


class Dispatcher:
    def __init__(self, factory=OneNote, mutex=com_mutex, timeout: float = 45) -> None:
        self.factory = factory
        self.mutex = mutex
        self.timeout = timeout
        self.queue = Queue()
        self.lock = Lock()
        self.thread = None
        self.closed = False

    def call(self, operation: Callable[[OneNote], T], timeout: float | None = None) -> T:
        future = Future()
        with self.lock:
            if self.closed:
                raise RuntimeError("OneNote dispatcher is closed")
            if self.thread is None:
                self.thread = Thread(target=self._run, name="OneNote STA", daemon=True)
                self.thread.start()
            self.queue.put((operation, future))
        try:
            return future.result(timeout or self.timeout)
        except TimeoutError:
            if not future.done() and not future.cancel():
                raise TimeoutError("OneNote operation is still running. Query get_operation_status or operation-status using the preview ID.") from None
            raise

    def _run(self) -> None:
        pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
        app = None
        try:
            while True:
                pythoncom.PumpWaitingMessages()
                try:
                    task = self.queue.get(timeout=0.2)
                except Empty:
                    continue
                if task is None:
                    break
                operation, future = task
                if not future.set_running_or_notify_cancel():
                    continue
                try:
                    with self.mutex():
                        if app is None:
                            try:
                                app = self.factory()
                            except (OSError, pythoncom.com_error, RuntimeError) as exc:
                                raise RuntimeError(
                                    "Cannot connect to OneNote. Open Office desktop OneNote "
                                    "in this Windows session and check COM registration."
                                ) from exc
                        result = operation(app)
                    future.set_result(result)
                except Exception as exc:  # noqa: BLE001 - forward the operation error to its caller
                    future.set_exception(exc.with_traceback(None))
        finally:
            if app is not None:
                app.close()
            pythoncom.CoUninitialize()

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.queue.put(None)
        if self.thread:
            self.thread.join(timeout=self.timeout)
