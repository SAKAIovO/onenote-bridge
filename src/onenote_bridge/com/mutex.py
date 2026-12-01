"""Coordinate complete OneNote operations across local server processes."""
from collections.abc import Iterator
from contextlib import contextmanager

import pywintypes
import win32api
import win32con
import win32event


@contextmanager
def named_mutex(name: str, timeout_ms: int) -> Iterator[None]:
    handle = win32event.CreateMutex(None, False, name)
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


def owner_present(name):
    # Per-attempt names have a single owner. Open without acquiring (mutexes are recursive).
    try:
        handle = win32event.OpenMutex(win32con.SYNCHRONIZE, False, name)
    except pywintypes.error as exc:
        if exc.winerror == 2:
            return False
        raise
    win32api.CloseHandle(handle)
    return True


def com_mutex():
    return named_mutex(r"Local\OneNoteBridge_COM", 15000)
