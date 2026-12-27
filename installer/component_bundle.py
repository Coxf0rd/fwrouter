"""Atomic completion of new, offline component directories on Linux."""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import stat


def validate_destination(destination: Path) -> None:
    if not destination.is_absolute() or ".." in destination.parts:
        raise ValueError("Bundle destination must be absolute without traversal")
    for ancestor in reversed(destination.parents):
        info = ancestor.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, os.geteuid()}
                or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
            raise ValueError("Untrusted bundle parent")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)


def finish_bundle(staging: Path, destination: Path) -> None:
    """Expose the complete tree once. Never exchange or overwrite an existing name."""
    validate_destination(destination)
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise OSError("Atomic no-replace rename unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    sync_tree(staging)
    parent_fd = os.open(destination.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        # RENAME_NOREPLACE closes the gap between the name check and rename.
        if rename(-100, os.fsencode(staging), parent_fd, os.fsencode(destination.name), 1):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), str(destination))
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def sync_tree(staging: Path) -> None:
    for _, _, files, directory_fd in os.fwalk(staging, topdown=False, follow_symlinks=False):
        for name in files:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        os.fsync(directory_fd)


def exchange(left: Path, right: Path) -> None:
    """Atomically exchange two existing managed entries on the same filesystem."""
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise OSError("Atomic exchange unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(left), -100, os.fsencode(right), 2):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
