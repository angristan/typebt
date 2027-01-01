"""Observe opens and reads, including those through another hard link, on Linux."""
import ctypes
import os
import select


class FileWatch:
    def __init__(self, *paths):
        if not paths:
            raise ValueError("empty watch list")
        libc = ctypes.CDLL(None, use_errno=True)
        self.fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1")
        for path in paths:
            if libc.inotify_add_watch(self.fd, os.fsencode(path), 0x20 | 1 | 2) < 0:  # OPEN, ACCESS, MODIFY
                code = ctypes.get_errno()
                self.close()
                raise OSError(code, "inotify_add_watch")

    def touched(self):
        return bool(select.select([self.fd], [], [], 0)[0])

    def close(self):
        os.close(self.fd)
