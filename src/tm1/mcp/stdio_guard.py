"""Keep the JSON streams private before the process loads native libraries."""

import os
import sys


def private_pipes():
    read, write = os.dup(0), os.dup(1)
    for fd in (read, write):
        os.set_inheritable(fd, False)
        if os.name == "nt":
            import msvcrt

            msvcrt.setmode(fd, os.O_BINARY)
    with open(os.devnull, "rb") as source, open(os.devnull, "wb") as sink:
        for fd in range(3):
            os.dup2((sink if fd else source).fileno(), fd, inheritable=False)
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        set_handle = ctypes.WinDLL("kernel32", use_last_error=True).SetStdHandle
        set_handle.argtypes = (wintypes.DWORD, wintypes.HANDLE)
        set_handle.restype = wintypes.BOOL
        for fd, kind in enumerate((-10, -11, -12)):
            if not set_handle(kind, msvcrt.get_osfhandle(fd)):
                raise ctypes.WinError(ctypes.get_last_error())
    sys.stdin = open(0, encoding="utf-8", closefd=False)
    sys.stdout = open(1, "w", encoding="utf-8", buffering=1, closefd=False)
    sys.stderr = open(2, "w", encoding="utf-8", buffering=1, closefd=False)
    return os.fdopen(read, "rb", buffering=0), os.fdopen(write, "wb", buffering=0)


def write_all(stream, payload):
    data = memoryview(payload)
    while data:
        size = stream.write(data)
        if not size:
            raise BrokenPipeError
        data = data[size:]
