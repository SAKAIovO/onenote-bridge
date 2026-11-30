"""Coordinate complete OneNote operations across local server processes."""
from collections.abc import Iterator
from contextlib import contextmanager

import win32api
import win32event


@contextmanager
def com_mutex(timeout_ms: int = 15000) -> Iterator[None]:
    handle = win32event.CreateMutex(None, False, r"Local\OneNoteBridge_COM")
    try:
        status = win32event.WaitForSingleObject(handle, timeout_ms)
        if status not in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED):
            raise TimeoutError("OneNote is busy in another process")
        try:
            yield
        finally:
            win32event.ReleaseMutex(handle)
    finally:
        win32api.CloseHandle(handle)
