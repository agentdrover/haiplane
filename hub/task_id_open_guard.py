"""Install a connection-open policy on the guarded process's SQLite library."""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
import os
from pathlib import Path
import sqlite3
import tempfile
import threading

import _sqlite3

from hub.task_id_admission import WriterAdmissionDenied


_MAIN = b"main"
_LOCAL = threading.local()
_INSTALL_LOCK = threading.Lock()
_READ_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
    sqlite3.SQLITE_TRANSACTION,
    sqlite3.SQLITE_SAVEPOINT,
}
_ATTACH_ACTIONS = {sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH}
_Authorizer = ctypes.CFUNCTYPE(
    ctypes.c_int,
    ctypes.c_void_p,
    ctypes.c_int,
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.c_char_p,
)
_AutoExtension = ctypes.CFUNCTYPE(
    ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p
)


@_Authorizer
def _read_only(_data, action, first, _second, _database, _source):
    try:
        if action in _READ_ACTIONS:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_PRAGMA and first == b"busy_timeout":
            return sqlite3.SQLITE_OK
    except BaseException:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_DENY


@_Authorizer
def _in_memory(_data, action, _first, _second, _database, _source):
    try:
        return sqlite3.SQLITE_DENY if action in _ATTACH_ACTIONS else sqlite3.SQLITE_OK
    except BaseException:
        return sqlite3.SQLITE_DENY


class _OpenGuard:
    def __init__(self) -> None:
        # Some Python builds export the built-in SQLite module's symbols
        # from the process rather than from a separately loaded module.
        library = ctypes.CDLL(getattr(_sqlite3, "__file__", None))
        self.filename = library.sqlite3_db_filename
        self.filename.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        self.filename.restype = ctypes.c_char_p
        self.readonly = library.sqlite3_db_readonly
        self.readonly.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        self.readonly.restype = ctypes.c_int
        self.authorizer = library.sqlite3_set_authorizer
        self.authorizer.argtypes = [ctypes.c_void_p, _Authorizer, ctypes.c_void_p]
        self.authorizer.restype = ctypes.c_int
        register = library.sqlite3_auto_extension
        register.argtypes = [ctypes.c_void_p]
        register.restype = ctypes.c_int
        self.callback = _AutoExtension(self.check)
        if register(ctypes.cast(self.callback, ctypes.c_void_p)) != sqlite3.SQLITE_OK:
            raise WriterAdmissionDenied("SQLite open policy registration failed")

    def check(self, connection, _error, _api) -> int:
        try:
            _LOCAL.callback_seen = True
            writable = getattr(_LOCAL, "writable", None)
            _LOCAL.writable = None
            filename = self.filename(connection, _MAIN)
            if filename == b"" and writable is None:
                return self.authorizer(connection, _in_memory, None)
            if filename and writable == filename:
                # The guarded connection replaces this provisional authorizer
                # after it has verified the file and installed its write guard.
                return self.authorizer(connection, _read_only, None)
            if filename and self.readonly(connection, _MAIN) == 1:
                return self.authorizer(connection, _read_only, None)
        except BaseException:
            # Never let an exception escape a ctypes callback into SQLite.
            return sqlite3.SQLITE_AUTH
        return sqlite3.SQLITE_AUTH


_guard: _OpenGuard | None = None  # The registered native callback must stay alive.
_guard_ready = False


def _check_open_policy() -> None:
    _LOCAL.callback_seen = False
    sqlite3.connect(":memory:").close()
    if not _LOCAL.callback_seen:
        raise WriterAdmissionDenied("SQLite did not invoke the open policy")
    with tempfile.TemporaryDirectory(prefix="haiplane-sqlite-policy-") as directory:
        _LOCAL.callback_seen = False
        try:
            sqlite3.connect(Path(directory) / "probe.db").close()
        except sqlite3.DatabaseError:
            if _LOCAL.callback_seen:
                return
            raise
    raise WriterAdmissionDenied("SQLite open policy admitted an unguarded file")


def install_open_guard() -> None:
    global _guard, _guard_ready
    with _INSTALL_LOCK:
        if _guard is not None:
            if not _guard_ready:
                raise WriterAdmissionDenied("SQLite open policy did not initialize")
            return
        try:
            _guard = _OpenGuard()
            _check_open_policy()
        except (AttributeError, OSError, sqlite3.Error) as exc:
            raise WriterAdmissionDenied(
                "could not initialize the SQLite open policy"
            ) from exc
        _guard_ready = True


@contextmanager
def guarded_native_open(path: Path):
    """Permit one native open on a thread after the broker's open check."""
    if getattr(_LOCAL, "writable", None) is not None:
        raise WriterAdmissionDenied("nested SQLite writer open")
    _LOCAL.writable = os.fsencode(path)
    try:
        yield
    finally:
        _LOCAL.writable = None
